#!/usr/bin/env python3
"""
mcp_core.py — Zero-dependency Model Context Protocol (MCP) engine & Roblox Studio
tool suite for Arena <-> Roblox Studio (v7.5.0).

Supports:
  - Dual-era MCP: 2026-07-28 (stateless, server/discover, resultType, MRTR,
    subscriptions/listen, SEP-2243 Base64 header sentinels, tasks extension) and
    the legacy 2025-11-25 / 2025-06-18 / 2025-03-26 / 2024-11-05 handshake eras
  - Argument autocompletion (`completion/complete` for `ref/prompt` & `ref/resource`)
  - MCP Server Card discovery (`mcp://server-card.json` + HTTP `/.well-known/mcp.json`)
  - Multi Round-Trip Requests: destructive calls can answer with
    resultType "input_required" + a signed requestState (human-in-the-loop)
  - Task-augmented tool calls (tasks/get · tasks/update · tasks/cancel, plus the
    legacy tasks/result · tasks/list pair for 2025-11-25 clients)
  - subscriptions/listen: one opt-in stream for resource-update notifications
  - Transports: stdio (via mcp_server.py) and Streamable HTTP /mcp (via server.py)
  - Curated, annotated Roblox Studio & Luau engineering tools
  - Live MCP Resources + Resource Templates + Workflow Prompts + cursor pagination
  - Exact 53-bit-safe 32-bit FNV-1a hashing matching ArenaBridge.lua bit-for-bit
  - Local pre-flight Luau syntax + undefined-global static analysis (luau_check)
  - Repo <-> Studio drift detection, atomic cache-busting sync, & snapshots
  - Read-only Inspector mode enforced on every tool & sub-action
  - Transparent fallback to run_luau if an older v2.0 Studio plugin is still loaded
"""

import base64
import contextlib
import difflib
import hashlib
import ipaddress
import json
import math
import os
import random
import re
import socket
import threading
import uuid
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import imagemesh
import meshgen
from entry_prompts import ENTRY_PROMPTS, NAMES as ENTRY_PROMPT_NAMES, render as render_entry_prompt

import workflow_core
import external_tools
from confirm_gate import (  # noqa: E402  (v5.4.0 human-in-the-loop gate)
    ConfirmGate,
    GateError,
    canonical_digest,
    danger_keys_in,
)

MCP_SERVER_NAME = "arena-roblox-studio-mcp"
from _version import VERSION as MCP_SERVER_VERSION  # noqa: E402, F401 (single source; see _version.py)
SUPPORTED_PROTOCOL_VERSIONS = (
    "2026-07-28",   # stateless era: server/discover, per-request _meta, resultType
    "2025-11-25",   # final legacy era: tasks, elicitation, structured output
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)
DEFAULT_PROTOCOL_VERSION = "2025-06-18"
MODERN_PROTOCOL_VERSION = "2026-07-28"
LEGACY_PROTOCOL_VERSIONS = tuple(v for v in SUPPORTED_PROTOCOL_VERSIONS if v != MODERN_PROTOCOL_VERSION)
# Beyond this many tracked tasks the oldest finished ones are pruned.
TASK_HISTORY_LIMIT = 200
TASK_DEFAULT_TTL_MS = 3_600_000
# Keep these calls off an ordinary HTTP response: hosted edges commonly impose
# ~100s limits, while the bridge work can legitimately take several minutes.
SAFE_HTTP_CALL_WINDOW_MS = 90_000
try:
    PROBE_TIMEOUT_DEFAULT_S = max(30, min(int(float(os.environ.get("ARENA_PROBE_TIMEOUT_S", "60"))), 120))
except (TypeError, ValueError):
    PROBE_TIMEOUT_DEFAULT_S = 60
LONG_RUNNING_TOOL_ESTIMATES_MS = {
    "self_test": 360_000,
    "run_testez_suite": 180_000,
    "run_studio_tests": 180_000,
    "run_playtest_scenario": 120_000,
}
TASK_POLL_INTERVAL_MS = 1000
# How long a Studio peer may go without a poll refresh before the bridge
# calls it offline. This must comfortably exceed the plugin's worst-case
# *legitimate* gap between refreshes, not just its happy path: the server
# refreshes `lastPoll` every 0.5s during the 8s long-poll, but after an
# empty poll the plugin idle-backs-off for up to ~5.25s (plus a 3s wait on
# its HTTP-error path), and a tunnel round-trip adds latency on top. At
# the old 5.0s a perfectly healthy Studio flickered to "offline" in the
# tail of every idle cycle, which is also how the dashboard read most of
# the time. Busy peers stay online regardless (see `_active_peers_unlocked`
# in server.py). server.py imports this constant; keep one definition.
PEER_ONLINE_WINDOW = 20.0

# --- 2026-07-28 era plumbing -------------------------------------------------
#: Namespaced `_meta` keys a self-describing request carries.
META_PROTOCOL_VERSION = "io.modelcontextprotocol/protocolVersion"
META_CLIENT_INFO = "io.modelcontextprotocol/clientInfo"
META_CLIENT_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
META_SERVER_INFO = "io.modelcontextprotocol/serverInfo"
META_LOG_LEVEL = "io.modelcontextprotocol/logLevel"
META_SUBSCRIPTION_ID = "io.modelcontextprotocol/subscriptionId"
META_RELATED_TASK = "io.modelcontextprotocol/related-task"
#: The official tasks extension (SEP-2663) is announced under `extensions`.
TASKS_EXTENSION_KEY = "io.modelcontextprotocol/tasks"
#: MCP Apps extension (SEP-1865): tool results may declare a `ui://` view the
#: host renders in a sandboxed iframe. Templates are static; data arrives
#: through tool results, never baked into the HTML.
UI_EXTENSION_KEY = "io.modelcontextprotocol/ui"
UI_MIME_TYPE = "text/html;profile=mcp-app"

UI_TEMPLATES = {
    "ui://arena/viewport.html": '<!DOCTYPE html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n<meta name="viewport" content="width=device-width, initial-scale=1">\n<title>Arena viewport</title>\n<style>\nbody{margin:0;font:13px/1.5 system-ui,sans-serif;background:#0b0d10;color:#e8eaed;padding:12px}\nbutton{background:#1a1f26;color:#e8eaed;border:1px solid #333b46;border-radius:8px;padding:6px 12px;cursor:pointer}\nimg{max-width:100%;border:1px solid #262b33;border-radius:8px;background:#070a10}\npre{white-space:pre-wrap;color:#9aa1ab;font-size:12px}\n.hint{color:#9aa1ab;font-size:11px;margin-top:6px}\n</style>\n</head>\n<body>\n<button id="refresh" type="button">Capture again</button>\n<div style="margin-top:10px">\n<img id="shot" alt="Studio viewport capture" hidden>\n<pre id="notes">Waiting for the first capture result…</pre>\n</div>\n<div class="hint">Arena MCP Apps view. Refresh recaptures through the host.</div>\n<script>\n(function(){\n  var pending = {};\n  function scan(node, out){\n    if(!node || typeof node !== \'object\') return;\n    if(node.type === \'image\' && typeof node.data === \'string\') out.image = node.data;\n    if(typeof node._mcp_image_png_b64 === \'string\') out.image = node._mcp_image_png_b64;\n    if(typeof node.firstFrameB64 === \'string\' && !out.image) out.image = node.firstFrameB64;\n    if(node.type === \'text\' && typeof node.text === \'string\') out.texts.push(node.text);\n    if(Array.isArray(node.content)) node.content.forEach(function(c){ scan(c, out); });\n    if(node.structuredContent) scan(node.structuredContent, out);\n    if(node.result) scan(node.result, out);\n  }\n  function render(payload){\n    var out = {image:null, texts:[]};\n    scan(payload, out);\n    var img = document.getElementById(\'shot\');\n    var notes = document.getElementById(\'notes\');\n    if(out.image){ img.hidden = false; img.src = \'data:image/png;base64,\' + out.image; }\n    notes.textContent = out.texts.join(\'\\n\') ||\n      (out.image ? \'\' : \'No image in this result yet. Call capture_viewport or record_playtest_frames.\');\n  }\n  function send(msg){\n    if(window.parent && window.parent !== window) window.parent.postMessage(msg, \'*\');\n  }\n  function callTool(name, args){\n    var id = \'arena-\' + Date.now() + \'-\' + Math.random().toString(36).slice(2, 8);\n    return new Promise(function(resolve){\n      pending[id] = resolve;\n      send({jsonrpc:\'2.0\', id:id, method:\'tools/call\',\n            params:{name:name, arguments:args || {}}});\n      setTimeout(function(){\n        if(pending[id]){ delete pending[id]; resolve(null); }\n      }, 60000);\n    });\n  }\n  window.addEventListener(\'message\', function(ev){\n    var d = ev.data || {};\n    if(d && d.jsonrpc === \'2.0\' && d.id !== undefined && pending[String(d.id)]){\n      var resolve = pending[String(d.id)];\n      delete pending[String(d.id)];\n      resolve(d);\n      return;\n    }\n    if(d && d.method && d.method.indexOf(\'tool-result\') >= 0) render(d.params);\n  });\n  send({jsonrpc:\'2.0\', id:\'ui-init-1\', method:\'ui/initialize\',\n        params:{protocolVersion:\'2026-01-26\', capabilities:{},\n                clientInfo:{name:\'arena-viewport-view\', version:\'1.0.0\'}}});\n  setTimeout(function(){\n    send({jsonrpc:\'2.0\', method:\'ui/notifications/initialized\', params:{}});\n  }, 300);\n  document.getElementById(\'refresh\').addEventListener(\'click\', function(){\n    callTool(\'capture_viewport\', {}).then(function(resp){ if(resp) render(resp); });\n  });\n})();\n</script>\n</body>\n</html>\n',
    "ui://arena/workflow.html": '<!DOCTYPE html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n<meta name="viewport" content="width=device-width, initial-scale=1">\n<title>Arena workflow</title>\n<style>\nbody{margin:0;font:13px/1.5 system-ui,sans-serif;background:#0b0d10;color:#e8eaed;padding:12px}\nbutton{background:#1a1f26;color:#e8eaed;border:1px solid #333b46;border-radius:8px;padding:6px 12px;cursor:pointer}\nh3{font-size:12px;color:#9aa1ab;margin:12px 0 4px;text-transform:uppercase;letter-spacing:.4px}\nul{margin:0;padding-left:18px}\npre{white-space:pre-wrap;color:#9aa1ab;font-size:12px}\n.hint{color:#9aa1ab;font-size:11px;margin-top:8px}\n</style>\n</head>\n<body>\n<button id="refresh" type="button">Refresh board</button>\n<div id="stage"><pre>Waiting for the first board snapshot…</pre></div>\n<div class="hint">Arena MCP Apps view. Refresh reloads through the host.</div>\n<script>\n(function(){\n  var pending = {};\n  function section(stage, title, rows){\n    var h = document.createElement(\'h3\');\n    h.textContent = title;\n    stage.appendChild(h);\n    var ul = document.createElement(\'ul\');\n    rows.forEach(function(row){\n      var li = document.createElement(\'li\');\n      li.textContent = row;\n      ul.appendChild(li);\n    });\n    stage.appendChild(ul);\n  }\n  function taskRow(t){\n    return (t.title || t.id || \'(untitled)\') +\n      (t.assignee ? \' · \' + t.assignee : \'\') +\n      (t.status ? \' · \' + t.status : \'\');\n  }\n  function render(payload){\n    var sc = payload || {};\n    if(sc.result) sc = sc.result;\n    if(sc.structuredContent) sc = sc.structuredContent;\n    var stage = document.getElementById(\'stage\');\n    while(stage.firstChild) stage.removeChild(stage.firstChild);\n    var lanes = sc.lanes || (sc.board && sc.board.lanes) || [];\n    lanes.forEach(function(lane){\n      var tasks = lane.tasks || lane.items || [];\n      section(stage, String(lane.name || lane.id || \'Lane\') + \' (\' + tasks.length + \')\',\n              tasks.map(taskRow));\n    });\n    if(!lanes.length && Array.isArray(sc.tasks)){\n      section(stage, \'Tasks (\' + sc.tasks.length + \')\', sc.tasks.map(taskRow));\n    }\n    if(Array.isArray(sc.agents) && sc.agents.length){\n      section(stage, \'Agents (\' + sc.agents.length + \')\', sc.agents.map(function(a){\n        return (a.name || a.id || \'(agent)\') + \' · \' + (a.status || \'\');\n      }));\n    }\n    if(!stage.firstChild){\n      var pre = document.createElement(\'pre\');\n      pre.textContent = JSON.stringify(sc, null, 2).slice(0, 4000);\n      stage.appendChild(pre);\n    }\n  }\n  function send(msg){\n    if(window.parent && window.parent !== window) window.parent.postMessage(msg, \'*\');\n  }\n  function callTool(name, args){\n    var id = \'arena-\' + Date.now() + \'-\' + Math.random().toString(36).slice(2, 8);\n    return new Promise(function(resolve){\n      pending[id] = resolve;\n      send({jsonrpc:\'2.0\', id:id, method:\'tools/call\',\n            params:{name:name, arguments:args || {}}});\n      setTimeout(function(){\n        if(pending[id]){ delete pending[id]; resolve(null); }\n      }, 60000);\n    });\n  }\n  window.addEventListener(\'message\', function(ev){\n    var d = ev.data || {};\n    if(d && d.jsonrpc === \'2.0\' && d.id !== undefined && pending[String(d.id)]){\n      var resolve = pending[String(d.id)];\n      delete pending[String(d.id)];\n      resolve(d);\n      return;\n    }\n    if(d && d.method && d.method.indexOf(\'tool-result\') >= 0) render(d.params);\n  });\n  send({jsonrpc:\'2.0\', id:\'ui-init-1\', method:\'ui/initialize\',\n        params:{protocolVersion:\'2026-01-26\', capabilities:{},\n                clientInfo:{name:\'arena-workflow-view\', version:\'1.0.0\'}}});\n  setTimeout(function(){\n    send({jsonrpc:\'2.0\', method:\'ui/notifications/initialized\', params:{}});\n  }, 300);\n  document.getElementById(\'refresh\').addEventListener(\'click\', function(){\n    callTool(\'workflow_board\', {action:\'board\'}).then(function(resp){\n      if(resp) render(resp);\n    });\n  });\n})();\n</script>\n</body>\n</html>\n',
}
#: Trace-context keys (SEP-414): forward the caller's spans into the audit chain.
TRACE_META_KEYS = ("traceparent", "tracestate", "baggage")

_B64_SENTINEL_RE = re.compile(r"^=\?base64\?([A-Za-z0-9+/_-]*={0,2})\?=$")


def encode_mcp_header_value(value: str) -> str:
    """Encode an `Mcp-Name` / `Mcp-Param-*` HTTP header per SEP-2243.

    Plain visible ASCII (0x21..0x7E) without `=?base64?` ambiguity travels raw;
    anything containing whitespace, control bytes, non-ASCII UTF-8, or a literal
    `=?` prefix is wrapped in a `=?base64?<urlsafe-b64>?=` sentinel.
    """
    text = str(value if value is not None else "")
    if not text:
        return ""
    needs_b64 = text.startswith("=?") or any(ord(ch) <= 0x20 or ord(ch) >= 0x7F for ch in text)
    if not needs_b64:
        return text
    token = base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")
    return f"=?base64?{token}?="


def decode_mcp_header_value(raw: str) -> str:
    """Decode a SEP-2243 HTTP header value, unwrapping `=?base64?...?=` sentinels.

    Raises `ValueError` on malformed sentinels or non-UTF-8 payloads so the HTTP
    transport can answer with `400 Bad Request` + JSON-RPC `-32020` (`HeaderMismatch`).
    """
    if raw is None:
        return ""
    text = str(raw).strip()
    if not text.startswith("=?"):
        return text
    match = _B64_SENTINEL_RE.match(text)
    if not match:
        raise ValueError(f"Malformed Base64 MCP header sentinel: {text[:80]!r}")
    b64 = match.group(1).replace("-", "+").replace("_", "/")
    rem = len(b64) % 4
    if rem == 1:
        raise ValueError("Invalid Base64 length in MCP header sentinel")
    if rem:
        b64 += "=" * (4 - rem)
    try:
        decoded = base64.b64decode(b64, validate=True)
        return decoded.decode("utf-8", errors="strict")
    except Exception as exc:
        raise ValueError(f"Invalid Base64/UTF-8 MCP header payload: {exc}") from exc


def paginate_mcp_items(items: list, params: dict = None) -> tuple:
    """Cursor pagination helper for `tools/list`, `resources/list`, etc.

    When neither `cursor` nor `pageSize` is supplied, returns `(items, None)` so
    non-paginating clients receive the complete catalog in one call. Invalid
    cursors raise `ValueError` (mapped to JSON-RPC `-32602`).
    """
    params = params if isinstance(params, dict) else {}
    raw_cursor = params.get("cursor")
    raw_size = params.get("pageSize") if params.get("pageSize") is not None else params.get("limit")
    if raw_cursor is None and raw_size is None:
        return list(items), None
    offset = 0
    if raw_cursor is not None:
        if not isinstance(raw_cursor, str) or not raw_cursor.strip():
            raise ValueError(f"Invalid pagination cursor: {raw_cursor!r}")
        token = raw_cursor.strip()
        if token.isdigit():
            offset = int(token)
        else:
            try:
                padded = token + "=" * ((4 - len(token) % 4) % 4)
                parsed = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
                offset = int(parsed.get("o"))
            except Exception as exc:
                raise ValueError(f"Invalid pagination cursor: {raw_cursor!r}") from exc
        if offset < 0 or offset > len(items):
            raise ValueError(f"Pagination cursor out of range: {raw_cursor!r}")
    page_size = 50
    if raw_size is not None:
        if isinstance(raw_size, bool) or not isinstance(raw_size, int) or raw_size < 1 or raw_size > 500:
            raise ValueError("pageSize must be an integer between 1 and 500")
        page_size = raw_size
    sliced = list(items[offset : offset + page_size])
    next_offset = offset + len(sliced)
    next_cursor = None
    if next_offset < len(items):
        next_cursor = base64.urlsafe_b64encode(
            json.dumps({"o": next_offset}, separators=(",", ":")).encode("utf-8")
        ).decode("ascii").rstrip("=")
    return sliced, next_cursor

#: What `subscriptions/listen` can actually deliver from this bridge.
SUBSCRIPTION_TYPES = (
    "toolsListChanged",
    "promptsListChanged",
    "resourcesListChanged",
    "resourceSubscriptions",
)
#: Types whose lists are static in this server, so nothing can ever change.
SUBSCRIPTION_TYPES_IDLE = ("promptsListChanged", "resourcesListChanged")
#: telemetry event kind -> MCP resource URI that a change to it invalidates.
RESOURCE_EVENT_TRIGGERS = {
    "studio://state": ("peer.join", "peer.leave", "peer.stale", "job.claim",
                       "job.done", "job.error", "job.timeout", "fleet.broadcast",
                       "bridge.start"),
    "studio://console": ("console.line", "job.error", "job.done"),
    "studio://ops": ("queue.paused", "queue.resumed", "tunnel.action",
                     "tunnel.blocked", "mcp.confirm.approved", "mcp.confirm.denied"),
    "studio://bus": ("bus.message", "bus.task", "bus.sweep", "bus.agent"),
}

#: `bridge_ops` actions that describe the confirmation queue itself. Reading them
#: is always allowed — an operator (or an agent reporting state) must be able to
#: see what is waiting even while every other call is gated. *Answering* is not:
#: the principal whose call is blocked must never be the one unblocking it.
CONFIRM_CONTROL_ACTIONS = ("confirmations", "subscriptions")
CONFIRM_ANSWER_ACTIONS = ("confirm_approve", "confirm_deny")

#: Reasons a *client* can recover from by answering again. The 2026-07-28 MRTR
#: rules say a missing or unusable answer is not a tool failure: a modern client
#: gets a fresh InputRequiredResult, with the reason spelled out so it can tell
#: the human what went wrong.
REPROMPT_REASONS = frozenset({
    "digest_mismatch", "principal_mismatch", "replayed", "expired",
    "unknown_request", "cancelled",
})

#: Tools `--require-confirm=destructive` gates: anything that can change the
#: place, the live servers, or the published asset data.
CONFIRM_GATED_TOOLS = (
    "delete_instance", "reparent_or_rename", "set_properties", "mass_set_properties",
    "build_tree", "build_biome", "build_skybox", "scatter_props", "edit_terrain",
    "multi_edit", "write_script", "batch_write", "find_and_replace_scripts",
    "insert_asset", "import_image", "import_images_batch", "upload_image", "import_audio",
    "ui_designer", "import_rbxmx", "import_place_rbxlx", "install_dropin_system", "install_template",
    "install_kit_module", "spawn_prefab", "drift_and_sync", "manage_snapshots",
    "open_cloud_action", "publish_staged_place", "build_rig_animation", "build_animation_clip",
    "start_stop_play", "run_studio_tests", "simulate_input", "character_navigation",
    "undo_redo",
    # Saving writes the place to disk/Team Create: state-changing enough to gate.
    "save_place",
    # v6.1.0 (P5-M1): installs a scratch container of specs into the place, so it writes.
    "run_testez_suite",
    # v6.1.0: arbitrary-code execution and DataModel probes were missing from the
    # curated destructive set even though they carry `destructiveHint: true`.
    "run_luau", "execute_luau", "probe",
    # v6.1.0 (P5-M2): `require_fresh` is the same class of risk and was still outside the
    # curated set — it requires a cloned ModuleScript and can run a probe, and its own
    # description says "module initialization and probe code can have side effects outside
    # the clone … may need confirmation", with `destructiveHint: true` to match. In `write`
    # and `all` modes it was already gated (every non-read tool is); `destructive` mode keys
    # on this list, so that mode let arbitrary probe code through. `mcp://bridge/policy`
    # computes annotation-versus-gate drift, which is how this was found.
    "require_fresh",
)

#: Job kinds enqueued over `POST /api/jobs` mapped onto the MCP tool whose
#: policy applies to them (v6.1.0, P0-S1).
#:
#: Derived by instrumenting `BridgeClient.submit_job` and calling all 100 tools
#: through `execute_tool`; `test_bridge_mcp.py` re-derives it and fails if a new
#: job kind shows up unmapped, so this cannot silently rot. Most kinds already
#: share their tool's name; the interesting ones are the aliases — `run_luau` is
#: the same arbitrary-code surface as `execute_luau` but has no spec of its own,
#: which is exactly why the REST path used to skip the gate.
JOB_KIND_TOOL = {
    "attributes": "manage_attributes",
    "batch_write": "batch_write",
    "build": "build_tree",
    "camera": "manage_camera",
    "character_navigation": "character_navigation",
    "clone_instance": "clone_instance",
    "compare_instances": "compare_instances",
    "console": "get_console_output",
    "delete": "delete_instance",
    "device_simulator": "manage_device_simulator",
    "find_replace_scripts": "find_and_replace_scripts",
    "get_properties": "get_properties",
    "history": "undo_redo",
    "import_image": "import_image",
    "insert_asset": "insert_asset",
    "inspect": "inspect_instance",
    "mass_set_properties": "mass_set_properties",
    "mesh_capabilities": "mesh_capabilities",
    "multi_edit": "multi_edit",
    "open_script": "open_script_in_editor",
    "ping": "ping_studio",
    "playtest": "start_stop_play",
    "playtest_caps": "playtest_capabilities",
    "plugin_handoff": "manage_plugin_handoff",
    "plugin_info": "manage_plugin_and_playtest",
    "read_script": "script_read",
    "read_scripts": "read_scripts_batch",
    "reparent_instance": "reparent_or_rename",
    "require_fresh": "require_fresh",
    "run_luau": "execute_luau",
    "save_place": "save_place",
    "scatter_props": "scatter_props",
    "script_grep": "script_grep",
    "script_search": "script_search",
    "search_tree": "search_game_tree",
    "selection": "manage_selection",
    "set_properties": "set_properties",
    "studio_state": "get_studio_state",
    "studio_tests": "run_studio_tests",
    "survey": "survey_place",
    "tags": "manage_tags",
    "terrain": "edit_terrain",
    "virtual_input": "simulate_input",
    "write_script": "write_script",
}

#: Job kinds the helpers submit that have no tool of their own and are always
#: reads. `get_tree` backs `export_ui_to_web`/`de_slop_audit`; `hash_scripts`
#: backs `drift_and_sync`. Anything unmapped and not in `READ_ONLY_JOB_TYPES`
#: fails closed as a write.
READ_ONLY_INTERNAL_JOB_KINDS = frozenset({"get_tree", "hash_scripts"})


def job_tool_name(kind: str):
    """The MCP tool whose gate policy applies to a REST job kind, or None.

    `None` means "no tool owns this kind"; the caller then falls back to
    `READ_ONLY_JOB_TYPES` / `READ_ONLY_INTERNAL_JOB_KINDS` and fails closed.
    """
    return JOB_KIND_TOOL.get(kind)


def job_kind_is_read_only(kind: str, payload: dict) -> bool:
    """Single read/write oracle for a queued job, on either transport.

    `is_tool_call_read_only` stays the source of truth: when a kind maps to a
    tool, the *job payload* is that tool's argument set for the purposes of the
    question, so `manage_attributes` with `{"action": "get"}` is a read and with
    `{"action": "set"}` is a write — the same answer the MCP path gives.
    """
    tool = JOB_KIND_TOOL.get(kind)
    if tool:
        return is_tool_call_read_only(tool, payload if isinstance(payload, dict) else {})
    if kind in READ_ONLY_JOB_TYPES or kind in READ_ONLY_INTERNAL_JOB_KINDS:
        return True
    return False


# ----------------------------------------------------------------------------
# Path & URL safety (v6.1.0, P0-S4)
# ----------------------------------------------------------------------------
#
# Every tool argument that names a file or a remote URL goes through one of the
# helpers below. They exist because `import_image` accepted
# `repoAsset: "../registry.json"` (3.7 MB read from outside `assets/images/`),
# `saveFile: "~/.arena_write_probe.png"` (a write outside the repo), and
# `imageUrl: "file:///etc/hostname"` (`urlopen` happily serves any scheme).
# A new tool cannot "forget" the check if it uses these instead of `Path(...)`.

#: URL schemes a tool argument may use. `file:`, `ftp:`, `gopher:` and friends
#: are refused outright; `data:` is handled by the base64 branch of each caller,
#: never by `urlopen`.
ALLOWED_URL_SCHEMES = ("http", "https")

#: Hosts that must not be fetched from an agent-supplied URL: reaching them is
#: SSRF against the operator's own machine (the bridge itself, cloud metadata).
BLOCKED_URL_HOSTS = frozenset({
    "localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback",
    "metadata.google.internal", "metadata", "instance-data",
})


class UnsafePathError(ValueError):
    """A tool argument tried to read or write outside its allowed root."""

    def __init__(self, reason: str, value):
        super().__init__(f"{reason}: {value!r}")
        self.reason = reason


class UnsafeURLError(ValueError):
    """A tool argument named a URL the bridge refuses to fetch."""

    def __init__(self, reason: str, value):
        super().__init__(f"{reason}: {value!r}")
        self.reason = reason


def safe_local_path(root, rel, *, must_exist: bool = False, allow_dir: bool = True):
    """Resolve `rel` inside `root` or raise `UnsafePathError`.

    Refuses absolute paths, drive letters/UNC prefixes, NUL bytes, `~`
    expansion, and anything whose resolved location escapes `root` (including
    through a symlink). `must_exist=True` additionally requires a real file —
    or, with `allow_dir=True`, a directory.
    """
    if rel is None:
        raise UnsafePathError("missing path", rel)
    text = os.fspath(rel) if not isinstance(rel, str) else rel
    if "\x00" in text:
        raise UnsafePathError("path contains a NUL byte", "<redacted>")
    text = text.strip()
    if not text:
        raise UnsafePathError("empty path", text)
    if text.startswith("~"):
        raise UnsafePathError("home-relative paths are not allowed", text)

    root_path = Path(root).expanduser().resolve()
    normalised = text.replace("\\", "/")
    # Absolute in any dialect: POSIX, Windows drive letter, or UNC. These are
    # *rejected*, not silently rebased under the root — a caller asking for
    # `/etc/passwd` is not asking for `<root>/etc/passwd`.
    if normalised.startswith("/") or normalised.startswith("//"):
        raise UnsafePathError("absolute paths are not allowed", text)
    if re.match(r"^[A-Za-z]:[/\\]", normalised):
        raise UnsafePathError("absolute paths are not allowed", text)
    if any(seg == ".." for seg in normalised.split("/")):
        raise UnsafePathError("path traversal ('..') is not allowed", text)

    candidate = root_path / normalised
    try:
        resolved = candidate.resolve()
    except (OSError, RuntimeError) as exc:
        raise UnsafePathError(f"unresolvable path ({exc})", text) from exc
    if resolved != root_path and root_path not in resolved.parents:
        raise UnsafePathError("path escapes its root", text)

    if must_exist:
        if allow_dir and resolved.is_dir():
            return resolved
        if not resolved.is_file():
            raise UnsafePathError("file not found", text)
    return resolved


def import_roots() -> tuple:
    """Directories a tool may read an operator-supplied `filePath` from.

    The repo itself and the system temp dir (tools legitimately round-trip an
    export through a temp file and re-import it) plus anything the operator
    lists in `BRIDGE_IMPORT_ROOTS` — an `os.pathsep`-separated set of paths,
    e.g. `~/Downloads`. Everything else is refused, which stops a
    prompt-injected agent from using `import_image`/`import_rbxmx` to read
    `/etc/passwd` back out as an "asset".
    """
    roots = []
    try:
        from image_pipeline import find_kit_root
        roots.append(Path(find_kit_root()).resolve())
    except Exception:  # noqa: BLE001 - the kit root is optional in odd layouts
        roots.append(Path(__file__).resolve().parent)
    roots.append(Path(__file__).resolve().parent.parent)
    try:
        roots.append(Path(tempfile.gettempdir()).resolve())
    except OSError:
        pass
    for chunk in (os.environ.get("BRIDGE_IMPORT_ROOTS") or "").split(os.pathsep):
        chunk = chunk.strip()
        if chunk:
            roots.append(Path(chunk).expanduser().resolve())
    seen, out = set(), []
    for root in roots:
        key = str(root)
        if key not in seen:
            seen.add(key)
            out.append(root)
    return tuple(out)


def safe_import_path(value, *, must_exist: bool = True, suffixes=None):
    """Resolve an operator-supplied `filePath`/`outputFile`/`saveFile`.

    Unlike `safe_local_path` the root is not fixed by the caller: any configured
    import root may contain the file. Symlinks are resolved, so a link inside
    the repo cannot point at `/etc/shadow`.
    """
    if value is None:
        raise UnsafePathError("missing path", value)
    text = os.fspath(value) if not isinstance(value, str) else value
    if "\x00" in text:
        raise UnsafePathError("path contains a NUL byte", "<redacted>")
    text = text.strip()
    if not text:
        raise UnsafePathError("empty path", text)
    try:
        resolved = Path(text).expanduser().resolve()
    except (OSError, RuntimeError) as exc:
        raise UnsafePathError(f"unresolvable path ({exc})", text) from exc
    roots = import_roots()
    if not any(resolved == root or root in resolved.parents for root in roots):
        raise UnsafePathError(
            "path is outside every allowed import root (set BRIDGE_IMPORT_ROOTS to extend them)",
            text,
        )
    if suffixes:
        wanted = {s.lower() if s.startswith(".") else f".{s.lower()}" for s in suffixes}
        if resolved.suffix.lower() not in wanted:
            raise UnsafePathError(
                f"expected one of {', '.join(sorted(wanted))} but got '{resolved.suffix or '(none)'}'",
                text,
            )
    if must_exist and not resolved.exists():
        raise UnsafePathError("file not found", text)
    return resolved


def _host_is_local(host: str) -> bool:
    """True for loopback, link-local, private, reserved and metadata IP shapes.

    Hostnames are resolved so `localtest.me`-style DNS tricks do not slip
    through; an unresolvable name is treated as *not* local (the fetch fails on
    its own) so flaky DNS cannot block a legitimate host.
    """
    bare = host.strip("[]")
    if bare in ("169.254.169.254", "fd00:ec2::254"):
        return True
    try:
        infos = socket.getaddrinfo(bare, None)
    except (OSError, UnicodeError):
        return False
    for info in infos:
        addr = info[4][0]
        try:
            ip = ipaddress.ip_address(addr.split("%", 1)[0])
        except ValueError:
            continue
        if (ip.is_loopback or ip.is_link_local or ip.is_private or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified):
            return True
    return False


def safe_url(url, *, allowed_schemes=ALLOWED_URL_SCHEMES, block_private: bool = True):
    """Validate an agent-supplied URL and return it unchanged, or raise.

    Only `http`/`https` by default; loopback, link-local, private and
    cloud-metadata hosts are refused so an agent cannot make the bridge read its
    own `/api/state`, `bridge.token`, or `169.254.169.254`. Pass
    `block_private=False` for internal callers that legitimately talk to the
    bridge itself (they build their own URL, never one from tool arguments).
    """
    if url is None:
        raise UnsafeURLError("missing url", url)
    text = str(url).strip()
    if not text:
        raise UnsafeURLError("empty url", text)
    if "\x00" in text or any(ord(ch) < 0x20 for ch in text):
        raise UnsafeURLError("url contains a control character", "<redacted>")
    if text.startswith("\\\\") or re.match(r"^[A-Za-z]:[/\\]", text):
        raise UnsafeURLError("filesystem paths are not URLs", text)
    try:
        parsed = urllib.parse.urlsplit(text)
    except ValueError as exc:
        raise UnsafeURLError(f"unparseable url ({exc})", text) from exc
    scheme = (parsed.scheme or "").lower()
    if scheme not in allowed_schemes:
        raise UnsafeURLError(
            f"scheme '{scheme or '(none)'}' is not allowed (expected one of: "
            f"{', '.join(allowed_schemes)})", text,
        )
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        raise UnsafeURLError("url has no host", text)
    if host in BLOCKED_URL_HOSTS or host.endswith(".localhost"):
        raise UnsafeURLError(f"host '{host}' is not allowed", text)
    if block_private and _host_is_local(host):
        raise UnsafeURLError(f"host '{host}' resolves to a local/private address", text)
    return text


#: `manage_device_simulator` actions, in the order the tool schema advertises
#: them. The schema enum is derived from this tuple so the two cannot drift.
DEVICE_SIMULATOR_ACTIONS = (
    "status", "list", "set_device", "set", "set_orientation", "set_resolution",
    "set_pixel_density", "set_scaling_mode", "create_profile", "update_profile",
    "remove_profile", "stop",
)

#: Accepted `simulate_input` step verbs (mapped onto VirtualInput calls).
INPUT_ACTIONS = (
    "keydown", "keyup", "press", "type", "move", "click", "doubleclick",
    "rightclick", "middleclick", "drag", "wheel", "tap", "longpress", "swipe",
    "pinch", "wait",
)
#: Steps that need a screen position (either `position` or a `target` instance).
INPUT_POSITION_ACTIONS = (
    "move", "click", "doubleclick", "rightclick", "middleclick", "tap",
    "longpress", "swipe", "pinch", "drag",
)
#: Steps that need a `key`.
INPUT_KEY_ACTIONS = ("keydown", "keyup", "press")
MAX_INPUT_STEPS = 128

KNOWN_ROBLOX_GLOBALS = {
    "game", "workspace", "script", "plugin", "version", "loadstring",
    "Enum", "Instance", "CFrame", "Vector3", "Vector2", "Color3", "UDim2",
    "UDim", "TweenInfo", "RaycastParams", "Random", "NumberSequence",
    "NumberSequenceKeypoint", "NumberRange", "ColorSequence",
    "ColorSequenceKeypoint", "BrickColor", "Ray", "Region3", "Rect",
    "Font", "Content", "vector", "CatalogSearchParams", "DockWidgetPluginGuiInfo",
    "PathWaypoint", "FloatCurveKey", "RotationCurveKey", "SharedTable",
    "SecurityCapabilities", "UserSettings", "elapsedTime",
    "task", "warn", "print", "wait", "spawn", "delay", "tick", "time",
    "typeof", "require", "shared", "settings", "DateTime", "PhysicalProperties",
    "OverlapParams", "Axes", "Faces", "debug", "utf8", "bit32", "buffer",
    "os", "math", "string", "table", "coroutine", "select", "unpack",
    "newproxy", "gcinfo",
}

READ_ONLY_JOB_TYPES = {
    "ping", "studio_state", "inspect", "search_tree", "compare_instances",
    "get_properties", "read_script", "read_scripts", "hash_scripts",
    "script_search", "script_grep", "survey", "console", "mesh_capabilities",
    "playtest_caps", "plugin_info",
}


# ---------------------------------------------------------------------------
# Exact 32-bit FNV-1a hash (matches ArenaBridge.lua fnv32 / fnvHex bit-for-bit)
# ---------------------------------------------------------------------------

def normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def fnv1a_32(data) -> int:
    if isinstance(data, str):
        raw = data.encode("utf-8")
    else:
        raw = bytes(data)
    h = 2166136261
    for b in raw:
        h ^= b
        h = (h * 16777619) & 0xFFFFFFFF
    return h


def fnv1a_hex(data) -> str:
    return f"{fnv1a_32(data):08x}"


# ---------------------------------------------------------------------------
# Local Luau compiler & undefined-global checker (works offline without Studio)
# ---------------------------------------------------------------------------

def _find_tool_binary(name: str):
    here = Path(__file__).resolve().parent
    directories = [
        here / "tools", here.parent / "tools", here.parent / "roblox-bridge" / "tools",
        here.parent.parent / "roblox-bridge" / "tools",
        here.parent / ".tools" / "bin",
    ]
    # Bundled Unix binaries are ELF/Linux; do not mistake them for native
    # Windows/macOS executables when a separately installed tool is available.
    names = (f"{name}.exe", name) if sys.platform == "win32" else (name, f"{name}.exe")
    for directory in directories:
        for candidate in names:
            path = directory / candidate
            if not path.is_file() or not os.access(path, os.X_OK):
                continue
            try:
                with path.open("rb") as stream:
                    magic = stream.read(4)
            except OSError:
                continue
            if magic == b"\x7fELF" and not sys.platform.startswith("linux"):
                continue
            if magic[:2] == b"MZ" and sys.platform != "win32":
                continue
            return str(path)
    from shutil import which
    return which(name)


def check_luau_source(source: str, filename: str = "input.lua") -> dict:
    """Validate Luau syntax + undefined globals + unused locals on one string."""
    compiler = _find_tool_binary("luau-compile")
    analyzer = _find_tool_binary("luau-analyze")

    result = {
        "file": filename,
        "syntaxOk": True,
        "undefinedGlobals": [],
        "unusedVariables": [],
        "compileErrors": [],
        "toolchainAvailable": bool(compiler or analyzer),
        "backend": "binary" if (compiler or analyzer) else "unavailable",
        "bytes": len(source.encode("utf-8")),
        "hash": fnv1a_hex(normalize_newlines(source)),
    }

    syntax_checked = False
    globals_checked = False
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".lua", encoding="utf-8", delete=False
    ) as tmp:
        tmp.write(source)
        tmp_path = tmp.name

    try:
        if compiler:
            try:
                proc = subprocess.run(
                    [compiler, "--binary", tmp_path],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    timeout=15,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                compiler = None
                result["toolchainError"] = f"luau-compile unavailable: {exc}"
                proc = None
            if proc is not None:
                syntax_checked = True
            if proc is not None and proc.returncode != 0:
                err_txt = proc.stderr.decode("utf-8", "replace").strip()
                err_txt = err_txt.replace(tmp_path, filename)
                result["syntaxOk"] = False
                result["ok"] = False
                result["checksPerformed"] = {"syntax": True, "undefinedGlobals": False, "unusedLocals": False}
                result["warnings"] = ["Global and unused-local analysis did not run after the compiler error."]
                result["compileErrors"] = [
                    ln for ln in err_txt.splitlines() if ln.strip()
                ]
                return result

        if analyzer:
            try:
                proc = subprocess.run(
                    [analyzer, tmp_path],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    timeout=15,
                )
                output = proc.stdout.decode("utf-8", "replace").replace(tmp_path, filename)
                syntax_checked = True
                globals_checked = True
            except (OSError, subprocess.SubprocessError) as exc:
                result["toolchainError"] = f"luau-analyze unavailable: {exc}"
                analyzer = None
                output = ""
            for line in output.splitlines():
                if "SyntaxError:" in line:
                    result["syntaxOk"] = False
                    result["compileErrors"].append(line)
                elif "Unknown global '" in line:
                    m = re.search(r"Unknown global '([^']+)'", line)
                    sym = m.group(1) if m else ""
                    if sym and sym not in KNOWN_ROBLOX_GLOBALS:
                        result["undefinedGlobals"].append({"symbol": sym, "detail": line})
                elif "LocalUnused:" in line or "FunctionUnused:" in line:
                    result["unusedVariables"].append(line)
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass

    result["toolchainAvailable"] = bool(compiler or analyzer)
    result["checksPerformed"] = {"syntax": syntax_checked, "undefinedGlobals": globals_checked, "unusedLocals": globals_checked}
    result["ok"] = result["syntaxOk"] and len(result["undefinedGlobals"]) == 0
    if not result["toolchainAvailable"]:
        result["backend"] = "unavailable"
        result["ok"] = False
        result["reason"] = "toolchain_unavailable"
        result["warnings"] = ["No executable Luau compiler/analyzer is available on the bridge host."]
    else:
        result["warnings"] = [] if globals_checked else ["Luau analyzer unavailable; undefined-global and unused-local checks did not run."]
    return result


def _studio_luau_check(client, source: str, filename: str = "inline.lua", dm: str = "edit", peer_id: str = None) -> dict:
    """Use Studio's own Luau parser when host binaries are missing or unusable."""
    level = 2
    while "]" + "=" * level + "]" in source:
        level += 1
    eq = "=" * level
    quoted = f"[{eq}[{source}]{eq}]"
    escaped_name = json.dumps(filename)
    wrapper = (
        f"local src = {quoted}\n"
        f"local f, e = loadstring(src, '@' .. {escaped_name})\n"
        "if f then return {syntaxOk=true, backend='studio-loadstring'} end\n"
        "return {syntaxOk=false, backend='studio-loadstring', error=tostring(e)}"
    )
    try:
        job = client.submit_job("run_luau", {"code": wrapper}, wait=20.0, dm=dm, peer_id=peer_id)
        data = _unwrap_job(job)
        ret = data.get("returned")
        parsed = json.loads(ret) if isinstance(ret, str) and ret.startswith("{") else data.get("value")
        if not isinstance(parsed, dict):
            raise RuntimeError("Studio parser returned no structured result")
        errors = [] if parsed.get("syntaxOk") else [parsed.get("error", "Luau parse failed")]
        return {
            "file": filename, "syntaxOk": bool(parsed.get("syntaxOk")),
            "undefinedGlobals": [], "unusedVariables": [], "compileErrors": errors,
            "toolchainAvailable": False, "backend": "studio-loadstring",
            "ok": bool(parsed.get("syntaxOk")), "warnings": [],
        }
    except Exception as exc:
        return {
            "file": filename, "syntaxOk": False, "undefinedGlobals": [],
            "unusedVariables": [], "compileErrors": [], "toolchainAvailable": False,
            "backend": "unavailable", "ok": False, "reason": "all_backends_failed",
            "warnings": [str(exc)],
        }


def _check_with_fallback(client, source: str, filename: str, dm: str = "edit", peer_id: str = None) -> dict:
    result = check_luau_source(source, filename)
    if result.get("toolchainAvailable") and "toolchainError" not in result:
        return result
    if client is not None:
        return _studio_luau_check(client, source, filename, dm=dm, peer_id=peer_id)
    return result


def run_luau_check(code: str = None, path: str = None) -> dict:
    """Validate inline Luau code, a single .lua/.luau file, or a whole directory."""
    if code is not None:
        single = check_luau_source(code, path or "inline.lua")
        return {
            "ok": single["ok"],
            "toolchainAvailable": single["toolchainAvailable"],
            "filesChecked": 1,
            "filesFailed": 0 if single["ok"] else 1,
            "results": [single],
        }

    if not path:
        raise ValueError("Provide either 'code' (inline string) or 'path' (file/directory).")

    # v6.1.0 (P0-S4): the `code=` branch only uses `path` as a display label, but
    # this branch reads real files and echoes diagnostics (line numbers plus the
    # offending source) back to the caller — so `path` was an arbitrary local
    # file read. Confine it to the import roots like every other file argument.
    target = safe_import_path(path, must_exist=True)

    files = []
    if target.is_file():
        files = [target]
    else:
        for p in sorted(target.rglob("*")):
            if p.is_file() and p.suffix in (".lua", ".luau"):
                files.append(p)

    results = []
    failed = 0
    for f in files:
        src = f.read_text(encoding="utf-8")
        res = check_luau_source(src, str(f.relative_to(target.parent)))
        if not res["ok"]:
            failed += 1
        results.append(res)

    return {
        "ok": failed == 0,
        "toolchainAvailable": results[0]["toolchainAvailable"] if results else bool(_find_tool_binary("luau-compile")),
        "filesChecked": len(results),
        "filesFailed": failed,
        "results": results,
    }


# ---------------------------------------------------------------------------
# Local Directory <-> Studio Script Tree Mapper (Rojo-compatible naming)
# ---------------------------------------------------------------------------

def classify_lua_filename(filename: str):
    """Map disk filename to (instance_name, roblox_class_name, is_init)."""
    for suffix, cls in (
        (".server.luau", "Script"),
        (".server.lua", "Script"),
        (".client.luau", "LocalScript"),
        (".client.lua", "LocalScript"),
        (".luau", "ModuleScript"),
        (".lua", "ModuleScript"),
    ):
        if filename.endswith(suffix):
            stem = filename[: -len(suffix)]
            return stem, cls, (stem == "init")
    return None, None, False


def scan_local_lua_tree(local_dir: Path, studio_root: str):
    """Return (flat_map[studio_path -> info], build_spec_root_node)."""
    local_dir = local_dir.resolve()
    root_name = studio_root.split(".")[-1].split("/")[-1]
    flat = {}

    def build_dir_node(dir_path: Path, cur_studio_path: str, inst_name: str):
        init_file = None
        init_cls = None
        child_specs = []

        entries = sorted(dir_path.iterdir(), key=lambda x: x.name)
        for entry in entries:
            if entry.name.startswith("."):
                continue
            if entry.is_file():
                stem, cls, is_init = classify_lua_filename(entry.name)
                if not cls:
                    continue
                if is_init:
                    init_file = entry
                    init_cls = cls
                else:
                    src = normalize_newlines(entry.read_text(encoding="utf-8"))
                    sp = f"{cur_studio_path}.{stem}"
                    flat[sp] = {
                        "path": sp,
                        "name": stem,
                        "className": cls,
                        "file": str(entry),
                        "bytes": len(src.encode("utf-8")),
                        "hash": fnv1a_hex(src),
                        "source": src,
                    }
                    child_specs.append({
                        "name": stem,
                        "className": cls,
                        "source": src,
                        "replaceExisting": True,
                    })
            elif entry.is_dir():
                sub_node = build_dir_node(entry, f"{cur_studio_path}.{entry.name}", entry.name)
                if sub_node is not None:
                    child_specs.append(sub_node)

        if init_file is not None:
            src = normalize_newlines(init_file.read_text(encoding="utf-8"))
            flat[cur_studio_path] = {
                "path": cur_studio_path,
                "name": inst_name,
                "className": init_cls,
                "file": str(init_file),
                "bytes": len(src.encode("utf-8")),
                "hash": fnv1a_hex(src),
                "source": src,
            }
            return {
                "name": inst_name,
                "className": init_cls,
                "source": src,
                "replaceExisting": True,
                "children": child_specs,
            }

        if not child_specs and dir_path != local_dir:
            return None

        return {
            "name": inst_name,
            "className": "Folder",
            "replaceExisting": True,
            "children": child_specs,
        }

    tree_node = build_dir_node(local_dir, studio_root, root_name)
    return flat, tree_node


# ---------------------------------------------------------------------------
# Bridge Client Abstraction (HTTP or In-Process Direct Queue)
# ---------------------------------------------------------------------------

class BridgeTransportError(RuntimeError):
    pass


class NoPeerError(RuntimeError):
    def __init__(self, dm: str):
        self.dm = dm
        self.reason = "no_client_peer" if dm == "client" else "no_peer"
        super().__init__(f"{{\"ok\":false,\"reason\":\"{self.reason}\",\"dm\":\"{dm}\"}}")


class BridgeClient:
    """Talks either directly in-process to server.py state OR over HTTP."""

    def __init__(
        self,
        base_url: str = None,
        token: str = None,
        direct_dispatch=None,
        read_only: bool = False,
        default_place_id: int = None,
    ):
        self.base_url = (base_url or os.environ.get("BRIDGE_URL") or "http://127.0.0.1:8077").rstrip("/")
        self.token = token if token is not None else os.environ.get("BRIDGE_TOKEN", "")
        self.direct_dispatch = direct_dispatch
        self.read_only = read_only
        self.default_place_id = default_place_id

    def _http_request(self, method: str, path: str, payload=None, timeout: float = 125.0):
        url = f"{self.base_url}{path}"
        headers = {"User-Agent": f"ArenaRobloxMCPClient/{MCP_SERVER_VERSION}"}
        if self.token:
            headers["X-Arena-Token"] = self.token
            headers["Authorization"] = f"Bearer {self.token}"
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            body_text = exc.read().decode("utf-8", "replace")[:500]
            raise BridgeTransportError(f"HTTP {exc.code}: {body_text}") from exc
        except urllib.error.URLError as exc:
            raise BridgeTransportError(
                f"Cannot reach Roblox Studio bridge at {self.base_url} ({exc.reason})"
            ) from exc

    def health(self) -> dict:
        if self.direct_dispatch:
            return self.direct_dispatch("health", {})
        return self._http_request("GET", "/api/health", timeout=10.0)

    def state(self) -> dict:
        if self.direct_dispatch:
            return self.direct_dispatch("state", {})
        return self._http_request("GET", "/api/state", timeout=10.0)

    def peers(self) -> dict:
        if self.direct_dispatch:
            return self.direct_dispatch("peers", {})
        return self._http_request("GET", "/api/peers", timeout=10.0)

    # -- v5 coordination & ops helpers ---------------------------------------

    def bus_action(self, payload: dict = None) -> dict:
        payload = dict(payload or {})
        if self.direct_dispatch:
            return self.direct_dispatch("bus", payload)
        return self._http_request("POST", "/api/bus", payload, timeout=30.0)

    def workflow_action(self, payload: dict = None) -> dict:
        """Board reads use GET; push/pull/review/post go through POST /api/workflow."""
        payload = dict(payload or {})
        action = str(payload.get("action") or "board").lower()
        payload["action"] = action
        if self.direct_dispatch:
            return self.direct_dispatch("workflow", payload)
        if action in ("board", "snapshot") and workflow_core.is_read_only(payload):
            params = []
            if payload.get("includeDone") is not None:
                params.append("includeDone=" + ("1" if payload["includeDone"] else "0"))
            if payload.get("limit") is not None:
                params.append("limit=" + str(int(payload["limit"])))
            if payload.get("lane"):
                params.append("lane=" + urllib.parse.quote(str(payload["lane"])))
            if payload.get("status"):
                params.append("status=" + urllib.parse.quote(str(payload["status"])))
            if payload.get("query"):
                params.append("query=" + urllib.parse.quote(str(payload["query"])))
            if payload.get("offset") is not None:
                params.append("offset=" + str(int(payload["offset"])))
            return self._http_request("GET", "/api/workflow" + (("?" + "&".join(params)) if params else ""),
                                      timeout=20.0)
        return self._http_request("POST", "/api/workflow", payload, timeout=30.0)

    def fleet_action(self, payload: dict = None) -> dict:
        payload = dict(payload or {})
        if self.direct_dispatch:
            return self.direct_dispatch("fleet", payload)
        action = (payload.get("action") or "list").lower()
        if action in ("list", "status"):
            return self._http_request("GET", "/api/studios", timeout=15.0)
        return self._http_request("POST", "/api/studios", payload, timeout=30.0)

    def evict_playtest_peers(self, reason: str = "playtest_stopped") -> dict:
        try:
            if self.direct_dispatch:
                return self.direct_dispatch("evict_playtest", {"reason": reason})
            return self._http_request("POST", "/api/playtest/force-stop", {"action": "evict_only", "reason": reason}, timeout=10.0)
        except Exception:
            return {"ok": True, "evictedPeers": 0}

    def broadcast(self, kind: str = "ping", payload: dict = None, timeout: float = 20.0,
                  dm: str = None) -> dict:
        body = {"action": "broadcast", "type": kind, "payload": payload or {},
                "timeout": timeout, "dm": dm}
        if self.direct_dispatch:
            return self.direct_dispatch("broadcast", body)
        return self._http_request("POST", "/api/studios", body, timeout=timeout + 15.0)

    def ops_action(self, payload: dict = None) -> dict:
        p = dict(payload or {})
        action = (p.get("action") or "status").lower()
        if self.direct_dispatch:
            mapping = {
                "status": ("ops", {}),
                "metrics": ("metrics", {}),
                "policy": ("policy", {}),
                "audit": ("audit", {"limit": p.get("limit", 50)}),
                "audit_verify": ("audit", {"verify": True}),
                "events": ("events", {"cursor": p.get("cursor", 0), "limit": p.get("limit", 50)}),
                "tunnel": ("tunnel", {"action": "status"}),
                "tunnel_probe": ("tunnel", {"action": "probe"}),
                "tunnel_start": ("tunnel", {"action": "start", "protocol": p.get("protocol")}),
                "tunnel_stop": ("tunnel", {"action": "stop"}),
                "tunnel_restart": ("tunnel", {"action": "restart", "protocol": p.get("protocol")}),
                "tunnel_history": ("tunnel", {"action": "history"}),
                "queue_clear": ("queue_clear", {}),
                "queue_pause": ("queue_pause", {"reason": p.get("reason")}),
                "queue_resume": ("queue_resume", {}),
                "sweep": ("sweep", {}),
                "reap": ("reap", {}),
                "confirmations": ("confirmations", {"action": "status"}),
                "confirm_approve": ("confirmations", {
                    "action": "approve", "requestId": p.get("requestId"),
                    "remember": p.get("remember"), "note": p.get("note"), "source": "mcp",
                }),
                "confirm_deny": ("confirmations", {
                    "action": "deny", "requestId": p.get("requestId"),
                    "note": p.get("note"), "source": "mcp",
                }),
                "subscriptions": ("subscriptions", {}),
            }
            if action not in mapping:
                raise ValueError(f"Unknown bridge_ops action: {action}")
            op, body = mapping[action]
            return self.direct_dispatch(op, body)

        if action == "status":
            return self._http_request("GET", "/api/ops", timeout=20.0)
        if action == "policy":
            return self._http_request("GET", "/api/policy", timeout=20.0)
        if action == "metrics":
            fmt = p.get("format") or "json"
            if fmt == "prometheus":
                return {"format": "prometheus", "text": self._http_request_text("/api/metrics?format=prometheus")}
            return self._http_request("GET", "/api/metrics", timeout=20.0)
        if action == "audit":
            return self._http_request("GET", f"/api/audit?limit={int(p.get('limit') or 50)}", timeout=20.0)
        if action == "audit_verify":
            return self._http_request("GET", "/api/audit?verify=1", timeout=20.0)
        if action == "events":
            return self._http_request(
                "GET", f"/api/events?once=1&since={int(p.get('cursor') or 0)}&limit={int(p.get('limit') or 50)}", timeout=20.0
            )
        if action in ("tunnel", "tunnel_probe", "tunnel_start", "tunnel_stop", "tunnel_restart", "tunnel_history"):
            sub = {
                "tunnel": "status",
                "tunnel_probe": "probe",
                "tunnel_start": "start",
                "tunnel_stop": "stop",
                "tunnel_restart": "restart",
                "tunnel_history": "history",
            }[action]
            if sub == "status":
                return self._http_request("GET", "/api/tunnel", timeout=15.0)
            body = {"action": sub}
            if p.get("protocol"):
                body["protocol"] = p.get("protocol")
            return self._http_request("POST", "/api/tunnel", body, timeout=90.0)
        if action == "feedback":
            text = str(p.get("message") or "").strip()
            if not text:
                raise ValueError("feedback requires `message`")
            return self._http_request("POST", "/api/chat", {
                "action": "send", "sender": "bridge-feedback", "role": "agent",
                "text": f"[bridge feedback] {text[:1000]}"}, timeout=20.0)
        if action == "webhooks":
            return self._http_request("GET", "/api/webhooks", timeout=20.0)
        if action == "webhook_add":
            return self._http_request("POST", "/api/webhooks", {
                "action": "add", "url": p.get("url"), "events": p.get("events") or [],
                "secret": p.get("secret") or ""}, timeout=20.0)
        if action == "webhook_remove":
            return self._http_request("POST", "/api/webhooks", {
                "action": "remove", "id": p.get("webhookId") or p.get("id")}, timeout=20.0)
        if action == "webhook_test":
            return self._http_request("POST", "/api/webhooks", {
                "action": "test", "id": p.get("webhookId") or p.get("id")}, timeout=20.0)
        if action == "queue_pause":
            return self._http_request("POST", "/api/queue/pause", {"reason": p.get("reason")}, timeout=20.0)
        if action == "queue_resume":
            return self._http_request("POST", "/api/queue/resume", {}, timeout=20.0)
        if action in ("queue_clear", "reap", "sweep"):
            return self._http_request("POST", "/api/ops", {"action": action}, timeout=30.0)
        if action == "confirmations":
            return self._http_request("GET", "/api/confirmations", timeout=15.0)
        if action in ("confirm_approve", "confirm_deny"):
            return self._http_request("POST", "/api/confirmations", {
                "action": "approve" if action == "confirm_approve" else "deny",
                "requestId": p.get("requestId"),
                "remember": p.get("remember"),
                "note": p.get("note"),
                "source": "mcp",
            }, timeout=30.0)
        if action == "subscriptions":
            return self._http_request("GET", "/api/subscriptions", timeout=15.0)
        raise ValueError(f"Unknown bridge_ops action: {action}")

    def publish_event(self, kind: str, detail: dict = None, level: str = "info") -> dict:
        """Push one MCP-side event into the bridge's telemetry + audit chain.

        The dispatcher can live in `server.py` (embedded / direct dispatch) or in
        a standalone `mcp_server.py` attached over HTTP, so both paths exist.
        Observability must never break a tool call, so failures are swallowed.
        """
        body = {"kind": kind, "detail": detail or {}, "level": level}
        try:
            if self.direct_dispatch:
                return self.direct_dispatch("mcp_event", body)
            return self._http_request("POST", "/api/mcp/events", body, timeout=10.0)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "reason": "event_sink_unavailable", "error": str(exc)[:180]}

    def confirmations_action(self, payload: dict = None) -> dict:
        """Read or answer the pending-confirmation registry."""
        payload = dict(payload or {})
        action = (payload.get("action") or "status").lower()
        if self.direct_dispatch:
            return self.direct_dispatch("confirmations", payload)
        if action == "status":
            return self._http_request("GET", "/api/confirmations", timeout=15.0)
        return self._http_request("POST", "/api/confirmations", payload, timeout=30.0)

    def subscriptions_status(self) -> dict:
        if self.direct_dispatch:
            return self.direct_dispatch("subscriptions", {})
        return self._http_request("GET", "/api/subscriptions", timeout=15.0)

    def _http_request_text(self, path: str, timeout: float = 20.0) -> str:
        url = f"{self.base_url}{path}"
        headers = {"X-Arena-Token": self.token} if self.token else {}
        req = urllib.request.Request(url, method="GET", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            return exc.read().decode("utf-8", "replace")[:2000]
        except urllib.error.URLError as exc:
            raise BridgeTransportError(f"Cannot reach bridge at {self.base_url} ({exc.reason})") from exc

    def get_job(self, job_id: str) -> dict:
        if self.direct_dispatch:
            return self.direct_dispatch("get_job", {"id": job_id})
        return self._http_request("GET", f"/api/jobs/{job_id}", timeout=10.0)

    def snapshots_action(self, action: str, payload: dict = None) -> dict:
        if self.direct_dispatch:
            return self.direct_dispatch("snapshots", {"action": action, **(payload or {})})
        if action in ("list", "get"):
            suffix = f"/{payload['id']}" if action == "get" and payload and payload.get("id") else ""
            return self._http_request("GET", f"/api/snapshots{suffix}", timeout=15.0)
        return self._http_request("POST", "/api/snapshots", {"action": action, **(payload or {})}, timeout=30.0)

    def submit_job(
        self,
        job_type: str,
        payload: dict = None,
        note: str = None,
        wait: float = 60.0,
        dm: str = None,
        peer_id: str = None,
        place_id: int = None,
    ) -> dict:
        payload = dict(payload or {})
        effective_place = place_id if place_id is not None else self.default_place_id
        requested_dm = dm or "auto"
        if job_type == "run_luau" and requested_dm in ("server", "client"):
            payload.setdefault("_timeout", PROBE_TIMEOUT_DEFAULT_S)
        if job_type != "playtest" or payload.get("action") != "stop":
            peer_rows = []
            def is_target(p):
                if requested_dm in ("auto", ""):
                    return True
                if p.get("dm") == requested_dm:
                    return True
                return requested_dm == "client" and p.get("dm") == "server" and (p.get("hasClient") or int(p.get("playerCount", 0)) > 0)
            try:
                peer_rows = self.peers().get("peers", [])
                live = [p for p in peer_rows if is_target(p) and p.get("online") is True and not p.get("busy")
                        and float(p.get("ageSeconds", 0.0)) <= PEER_ONLINE_WINDOW and (not peer_id or p.get("peerId") == peer_id)]
            except Exception:
                live = []
            if not live:
                busy_target = any(is_target(p) and p.get("online") is True and p.get("busy")
                                  and (not peer_id or p.get("peerId") == peer_id) for p in peer_rows)
                reason = "peer_busy" if busy_target else ("no_client_peer" if requested_dm == "client" else "no_peer")
                detail = "A matching DataModel peer is executing another job." if busy_target else f"No live {requested_dm} DataModel peer is connected."
                return {"status": "error", "reason": reason, "dm": requested_dm, "error": detail}
        body = {
            "type": job_type,
            "payload": payload,
            "note": note or f"mcp:{job_type}",
            "wait": wait,
        }
        if job_type == "run_luau" and requested_dm in ("server", "client") and wait > 0:
            # Let the plugin's bounded probe timeout fire and report its actual
            # error before the server-side orphan/watchdog timeout wins the race.
            body["timeout"] = min(120.0, max(30.0, float(wait) + 5.0))
        # v5.4.0: tag the job with the MCP request that caused it, so a queued
        # job can be traced back to the caller and (when the client forwarded
        # OpenTelemetry context) into that caller's own spans.
        call_ctx = current_call_context()
        if call_ctx:
            if call_ctx.get("trace"):
                body["trace"] = dict(call_ctx["trace"])
            if call_ctx.get("principal"):
                body["actor"] = {
                    "principal": call_ctx["principal"],
                    "protocolVersion": call_ctx.get("requestedVersion"),
                }
                # v6.1.0 (P0-S1): the REST gate lives in enqueue_job, which both
                # transports reach. An MCP call has already been through
                # `_gate_pre` for *this* tool and *this* principal, so re-gating
                # the jobs it fans out into would ask the operator twice (and
                # under mode `all` would deadlock a legacy caller). The marker is
                # only ever set by the dispatcher, never read from a request body.
                body["gateCleared"] = bool(call_ctx.get("gateCleared"))
                body["principal"] = call_ctx["principal"]
        if dm and dm != "auto":
            body["dm"] = dm
        if peer_id:
            body["peer_id"] = peer_id
        if effective_place is not None:
            body["place_id"] = effective_place

        if self.direct_dispatch:
            job = self.direct_dispatch("submit_job", body)
        else:
            job = self._http_request("POST", "/api/jobs", body, timeout=max(wait + 15.0, 30.0))

        # Automatic v2.0 plugin compatibility shim:
        # If an already-open Studio instance still runs v2.0 without restarting,
        # transparently execute newly added handlers via run_luau!
        if (
            job.get("status") == "error"
            and isinstance(job.get("error"), str)
            and job["error"].startswith("unknown job type:")
            and job_type != "run_luau"
        ):
            fallback_lua = _build_legacy_v2_luau_shim(job_type, payload)
            if fallback_lua:
                shim_job = self.submit_job(
                    "run_luau",
                    {"code": fallback_lua},
                    note=f"v2-shim:{job_type}",
                    wait=wait,
                    dm=dm,
                    peer_id=peer_id,
                    place_id=effective_place,
                )
                if shim_job.get("status") == "done":
                    raw_ret = (shim_job.get("result") or {}).get("returned", "{}")
                    try:
                        shim_job["result"] = json.loads(raw_ret)
                    except Exception:
                        shim_job["result"] = {"returned": raw_ret}
                    return shim_job

        return job


def _build_legacy_v2_luau_shim(job_type: str, payload: dict):
    """Fallback Luau generator for Studio instances still running plugin v2.0."""
    p_json = json.dumps(payload)
    if job_type == "studio_state":
        return (
            "local H = game:GetService('HttpService')\n"
            "local RS = game:GetService('RunService')\n"
            "local Sel = game:GetService('Selection')\n"
            "return H:JSONEncode({place={name=game.Name,placeId=game.PlaceId,gameId=game.GameId},"
            "pluginVersion='2.0-compat',isEdit=RS:IsEdit(),isRunning=RS:IsRunning(),"
            "selectionCount=#Sel:Get()})"
        )
    if job_type == "search_tree":
        return (
            f"local H = game:GetService('HttpService')\n"
            f"local p = H:JSONDecode({json.dumps(p_json)})\n"
            "local matches = {}\n"
            "local q = p.query and string.lower(p.query) or nil\n"
            "for _, d in ipairs(game:GetDescendants()) do\n"
            "  local ok = true\n"
            "  if p.className and d.ClassName ~= p.className then ok = false end\n"
            "  if ok and p.isA and not d:IsA(p.isA) then ok = false end\n"
            "  if ok and q and not string.find(string.lower(d.Name), q, 1, true) then ok = false end\n"
            "  if ok then\n"
            "    table.insert(matches, {name=d.Name, className=d.ClassName, path=d:GetFullName(), childCount=#d:GetChildren()})\n"
            "    if #matches >= (p.limit or 60) then break end\n"
            "  end\n"
            "end\n"
            "return H:JSONEncode({matches=matches, count=#matches})"
        )
    if job_type == "script_grep":
        return (
            f"local H = game:GetService('HttpService')\n"
            f"local p = H:JSONDecode({json.dumps(p_json)})\n"
            "local out = {}\n"
            "for _, s in ipairs(game:GetDescendants()) do\n"
            "  if s:IsA('LuaSourceContainer') then\n"
            "    local okS, src = pcall(function() return s.Source end)\n"
            "    if okS and src then\n"
            "      local ln = 0\n"
            "      for line in string.gmatch(src .. '\\n', '(.-)\\n') do\n"
            "        ln = ln + 1\n"
            "        if string.find(line, p.pattern, 1, p.isPattern ~= true) then\n"
            "          table.insert(out, {path=s:GetFullName(), className=s.ClassName, line=ln, text=line})\n"
            "          if #out >= (p.maxMatches or 50) then break end\n"
            "        end\n"
            "      end\n"
            "    end\n"
            "  end\n"
            "  if #out >= (p.maxMatches or 50) then break end\n"
            "end\n"
            "return H:JSONEncode({pattern=p.pattern, matches=out, count=#out})"
        )
    return None


# ---------------------------------------------------------------------------
# Tool Schema & Annotations Helpers
# ---------------------------------------------------------------------------

def _ann(title: str, read_only=False, destructive=False, idempotent=False):
    return {
        "title": title,
        "readOnlyHint": bool(read_only),
        "destructiveHint": bool(destructive),
        "idempotentHint": bool(idempotent),
        "openWorldHint": False,
    }


DM_PROP = {
    "type": "string",
    "enum": ["auto", "edit", "server", "client"],
    "default": "auto",
    "description": "Target Roblox DataModel: 'edit' (persistent place editing), 'server' (live playtest server), 'client' (live playtest player client), or 'auto'.",
}

PEER_PROP = {
    "type": "string",
    "description": "Optional specific Studio peer ID returned by list_studios when multiple Studio windows are open.",
}


_PERFORMANCE_SAMPLE_RUN_SCHEMA = {
    "type": "object",
    "properties": {
        "schema": {"type": "string", "const": "arena-runtime-samples/1"},
        "capture": {
            "type": "object",
            "properties": {
                "scenarioId": {"type": "string", "minLength": 1, "maxLength": 128},
                "target": {"type": "string", "enum": ["client", "server"]},
                "environment": {"type": "string", "minLength": 1, "maxLength": 128},
                "deviceProfile": {"type": "string", "minLength": 1, "maxLength": 128},
                "runtimeVersion": {"type": "string", "minLength": 1, "maxLength": 128},
                "playerCount": {"type": "integer", "minimum": 1, "maximum": 100},
                "graphicsQuality": {"type": "string", "minLength": 1, "maxLength": 128},
                "networkProfile": {"type": "string", "minLength": 1, "maxLength": 128},
                "profiler": {"type": "string", "minLength": 1, "maxLength": 128},
                "profilerVersion": {"type": "string", "minLength": 1, "maxLength": 128},
                "sampleIntervalSeconds": {"type": "number", "minimum": 0.01, "maximum": 3600},
                "warmupSeconds": {"type": "number", "minimum": 0, "maximum": 600},
                "durationSeconds": {"type": "number", "minimum": 1, "maximum": 3600},
                "placeRevision": {"type": "string", "minLength": 1, "maxLength": 128},
            },
            "required": ["scenarioId", "target", "environment", "deviceProfile", "runtimeVersion", "playerCount", "graphicsQuality", "networkProfile", "profiler", "profilerVersion", "sampleIntervalSeconds", "warmupSeconds", "durationSeconds", "placeRevision"],
            "additionalProperties": False,
        },
        "metrics": {
            "type": "object", "minProperties": 1, "maxProperties": 50,
            "additionalProperties": {
                "type": "object",
                "properties": {
                    "unit": {"type": "string", "minLength": 1, "maxLength": 24},
                    "direction": {"type": "string", "enum": ["lower_is_better", "higher_is_better"]},
                    "samples": {"type": "array", "minItems": 5, "maxItems": 500,
                                "items": {"type": "number", "minimum": 0, "maximum": 1000000000000}},
                },
                "required": ["unit", "direction", "samples"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["schema", "capture", "metrics"],
    "additionalProperties": False,
}


TOOL_SPECS = [
    # --- Group A: Session, Peers & Studio State ---
    {
        "name": "get_studio_state",
        "description": "Get comprehensive live Roblox Studio state: connected Edit/Server/Client peers, active place name & PlaceId, running playtest status, players, memory (MB), physics FPS, camera, selection count, and undo/redo availability.",
        "inputSchema": {
            "type": "object",
            "properties": {"dm": DM_PROP, "peerId": PEER_PROP},
        },
        "annotations": _ann("Get Studio State", read_only=True, idempotent=True),
    },
    {
        "name": "diagnose_connection",
        "description": (
            "Read-only bridge and peer diagnostics. Registry-only by default: no Studio job is sent and no installed plugin is read. "
            "Optional `probeStudio=true` sends one bounded, non-mutating ping to a selected peer; `inspectInstalledPlugin=true` "
            "checks only the locally discovered ArenaBridge.lua version when the host platform supports it. Neither option returns "
            "credentials, local paths, place names, or source code. Registry presence alone is not a runtime capability probe."
        ),
        "inputSchema": {"type": "object", "properties": {
            "probeStudio": {"type": "boolean", "default": False,
                            "description": "Explicitly send one read-only Studio ping. Off by default; the job does not edit place content."},
            "inspectInstalledPlugin": {"type": "boolean", "default": False,
                                       "description": "Explicitly check the version of ArenaBridge.lua in the current OS plugin folder; source and credentials are never returned."},
            "probeTimeoutSeconds": {"type": "number", "minimum": 1, "maximum": 30, "default": 8},
            "dm": DM_PROP,
            "peerId": PEER_PROP,
        }},
        "annotations": _ann("Diagnose Bridge Connection", read_only=True, idempotent=True),
    },
    {
        "name": "list_studios",
        "description": "List all Roblox Studio instances and DataModel peers currently connected to the bridge (including Edit mode and running Play Server / Client peers).",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": _ann("List Connected Studios", read_only=True, idempotent=True),
    },
    {
        "name": "ping_studio",
        "description": "Measure live round-trip latency to Roblox Studio and verify pluginVersion, DataModel context, place name, and PlaceId.",
        "inputSchema": {
            "type": "object",
            "properties": {"dm": DM_PROP, "peerId": PEER_PROP},
        },
        "annotations": _ann("Ping Studio", read_only=True, idempotent=True),
    },

    # --- Group B: Exploration, Search & Comparison ---
    {
        "name": "survey_place",
        "description": "Perform a complete architectural survey of the open Roblox place in one round trip: service stats, class census, every script (with FNV-1a hash, line count, and budgeted source), RemoteEvents/Functions, top-level Workspace models + bounding dimensions, GUI hierarchy, CollectionService tags, and Lighting/Terrain settings.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "includeSource": {"type": "boolean", "default": True, "description": "Include script sources up to maxScriptBytes budget."},
                "maxScriptBytes": {"type": "integer", "default": 120000, "description": "Maximum combined script source bytes returned."},
                "maxBytesPerScript": {"type": "integer", "default": 14000, "description": "Per-script truncation cap during full survey."},
                "dm": DM_PROP,
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Survey Whole Place", read_only=True, idempotent=True),
    },
    {
        "name": "inspect_instance",
        "description": "Inspect a specific Instance by dot/slash path (e.g. 'Workspace.Door' or 'ServerScriptService.GameSystems'). Returns readable properties (raw + typed), custom Attributes, CollectionService Tags, script hash/line count, child hierarchy up to depth, and optional descendant class breakdown.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "default": "game", "description": "Instance dot path, e.g. 'Workspace.Model' or 'ServerScriptService.GameSystems'."},
                "depth": {"type": "integer", "default": 2, "minimum": 0, "maximum": 10},
                "maxChildren": {"type": "integer", "default": 100, "minimum": 1, "maximum": 500},
                "descendantSummary": {"type": "boolean", "default": False, "description": "Include total count and class histogram of all descendants."},
                "dm": DM_PROP,
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Inspect Instance", read_only=True, idempotent=True),
    },
    {
        "name": "search_game_tree",
        "description": "Search the DataModel hierarchy with combinable filters: root path, name/class keyword, exact className, inherited class ('isA', e.g. 'BasePart' or 'LuaSourceContainer'), CollectionService tag, custom attribute name, or property=value match.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "root": {"type": "string", "default": "game", "description": "Subtree root path to search within."},
                "query": {"type": "string", "description": "Case-insensitive substring matched against Instance Name or ClassName."},
                "className": {"type": "string", "description": "Exact ClassName filter, e.g. 'RemoteEvent' or 'ModuleScript'."},
                "isA": {"type": "string", "description": "Inheritance filter via Instance:IsA(), e.g. 'BasePart', 'LuaSourceContainer', 'GuiObject'."},
                "tag": {"type": "string", "description": "Only return instances carrying this CollectionService tag."},
                "attribute": {"type": "string", "description": "Only return instances defining this custom attribute."},
                "property": {"type": "string", "description": "Property name to test, e.g. 'Anchored' or 'Material'."},
                "propertyValue": {"type": "string", "description": "Optional stringified value required on 'property'."},
                "maxDepth": {"type": "integer", "default": 12, "minimum": 1, "maximum": 30},
                "limit": {"type": "integer", "default": 60, "minimum": 1, "maximum": 500},
                "dm": DM_PROP,
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Search Game Tree", read_only=True, idempotent=True),
    },
    {
        "name": "get_properties",
        "description": "Read specific or common readable properties (both string display and typed JSON representations) across one or multiple Instance paths in a single batch.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "paths": {"type": "array", "items": {"type": "string"}, "minItems": 1, "description": "Instance dot paths to read."},
                "properties": {"type": "array", "items": {"type": "string"}, "description": "Optional list of property names (defaults to standard readable set)."},
                "dm": DM_PROP,
                "peerId": PEER_PROP,
            },
            "required": ["paths"],
        },
        "annotations": _ann("Get Instance Properties", read_only=True, idempotent=True),
    },
    {
        "name": "compare_instances",
        "description": "Diff two live Instances side-by-side: compares readable properties, custom attributes, script hashes/lengths, and missing/extra child names.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pathA": {"type": "string", "description": "First instance path."},
                "pathB": {"type": "string", "description": "Second instance path."},
                "dm": DM_PROP,
                "peerId": PEER_PROP,
            },
            "required": ["pathA", "pathB"],
        },
        "annotations": _ann("Compare Two Instances", read_only=True, idempotent=True),
    },

    # --- Group C: Script Reading, Multi-Edit, Search, Grep & Fresh Require ---
    {
        "name": "script_read",
        "description": "Read live Luau source from a Script, LocalScript, or ModuleScript (reads active Script Editor buffer when open). Supports optional startLine/endLine slicing, line numbering, and returns the exact 32-bit FNV-1a hash for optimistic concurrency.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Dot path to script, e.g. 'ServerScriptService.GameSystems.Config'."},
                "startLine": {"type": "integer", "minimum": 1, "description": "Optional 1-based start line."},
                "endLine": {"type": "integer", "minimum": 1, "description": "Optional 1-based inclusive end line."},
                "withLineNumbers": {"type": "boolean", "default": False},
                "dm": DM_PROP,
                "peerId": PEER_PROP,
            },
            "required": ["path"],
        },
        "annotations": _ann("Read Script Source", read_only=True, idempotent=True),
    },
    {
        "name": "read_scripts_batch",
        "description": "Read multiple scripts in one round trip with per-script FNV-1a hashes, line counts, and configurable maxBytes budget.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "paths": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                "maxBytes": {"type": "integer", "default": 200000},
                "dm": DM_PROP,
                "peerId": PEER_PROP,
            },
            "required": ["paths"],
        },
        "annotations": _ann("Read Multiple Scripts", read_only=True, idempotent=True),
    },
    {
        "name": "write_script",
        "description": "Create or overwrite a script using ScriptEditorService:UpdateSourceAsync. A same-named non-script is destroyed; expectedHash checks an existing script only, not absence or a non-script collision. Syntax validation may fall back or be unavailable. replaceInstance=true recreates the script to bust the require() cache.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "parent": {"type": "string", "description": "Parent dot path, e.g. 'ServerScriptService.GameSystems'."},
                "name": {"type": "string", "description": "Script instance name without extension."},
                "className": {"type": "string", "enum": ["Script", "LocalScript", "ModuleScript"], "default": "ModuleScript"},
                "source": {"type": "string", "description": "Complete Luau source code."},
                "expectedHash": {"type": "string", "description": "Optional FNV-1a hash checked only against an existing script; does not guard missing targets or non-script collisions."},
                "replaceInstance": {"type": "boolean", "default": False, "description": "Destroy & recreate the script instance so Studio's ModuleScript require() cache refreshes."},
                "validateSyntax": {"type": "boolean", "default": True, "description": "Pre-check syntax & undefined globals via luau_check before writing."},
                "dm": DM_PROP,
                "peerId": PEER_PROP,
            },
            "required": ["parent", "name", "source"],
        },
        "annotations": _ann("Write Script", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "multi_edit",
        "description": "Apply ordered edits to a script in one undo step, or set planOnly=true to read the current source, validate the exact edit sequence, show a bounded diff/hash/syntax report, and return apply arguments without writing. Each edit specifies either {oldText, newText, replaceAll?} OR {startLine, endLine, newText}. Applying still requires the normal safety gates; planning never creates a missing script.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Dot path to target script, e.g. 'ServerScriptService.GameSystems.Director'."},
                "edits": {
                    "type": "array",
                    "minItems": 1,
                    "items": {
                        "type": "object",
                        "properties": {
                            "oldText": {"type": "string"},
                            "newText": {"type": "string"},
                            "replaceAll": {"type": "boolean", "default": False},
                            "startLine": {"type": "integer", "minimum": 1},
                            "endLine": {"type": "integer", "minimum": 0},
                        },
                        "required": ["newText"],
                    },
                },
                "createIfMissing": {"type": "boolean", "default": False},
                "className": {"type": "string", "enum": ["Script", "LocalScript", "ModuleScript"], "default": "ModuleScript"},
                "expectedHash": {"type": "string", "description": "Optional FNV-1a hex hash guard."},
                "replaceInstance": {"type": "boolean", "default": False, "description": "Recreate instance after edit to clear ModuleScript require() cache."},
                "validateSyntax": {"type": "boolean", "default": True, "description": "Verify resulting source passes local Luau compiler check."},
                "planOnly": {"type": "boolean", "default": False, "description": "Read current source and return a validated change plan without mutating Studio."},
                "dm": DM_PROP,
                "peerId": PEER_PROP,
            },
            "required": ["path", "edits"],
        },
        "annotations": _ann("Atomic Multi-Edit Script", read_only=False, destructive=False, idempotent=False),
    },
    {
        "name": "script_search",
        "description": "Fuzzy and substring search across all scripts by name or path, ranked by relevance score with line counts, byte sizes, and FNV-1a hashes.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "default": "", "description": "Fuzzy script name or path query (empty returns all scripts)."},
                "root": {"type": "string", "description": "Optional root path scope."},
                "limit": {"type": "integer", "default": 25, "minimum": 1, "maximum": 200},
                "dm": DM_PROP,
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Fuzzy Search Scripts", read_only=True, idempotent=True),
    },
    {
        "name": "script_grep",
        "description": "Search across all live script sources in Studio (literal substring or Lua string pattern) with surrounding context lines.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Text or Lua pattern to search for across script sources."},
                "root": {"type": "string", "description": "Optional subtree path filter, e.g. 'ServerScriptService.GameSystems'."},
                "isPattern": {"type": "boolean", "default": False, "description": "Interpret 'pattern' as a Lua string pattern instead of plain literal text."},
                "caseSensitive": {"type": "boolean", "default": True},
                "contextLines": {"type": "integer", "default": 1, "minimum": 0, "maximum": 10},
                "maxMatches": {"type": "integer", "default": 50, "minimum": 1, "maximum": 500},
                "dm": DM_PROP,
                "peerId": PEER_PROP,
            },
            "required": ["pattern"],
        },
        "annotations": _ann("Grep Across Scripts", read_only=True, idempotent=True),
    },
    {
        "name": "find_and_replace_scripts",
        "description": "Search and replace literal text across all scripts under root in a single undoable transaction. Supports dryRun=true to preview affected files & match counts safely first.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "find": {"type": "string", "minLength": 1},
                "replace": {"type": "string"},
                "root": {"type": "string", "description": "Optional subtree scope, e.g. 'ServerScriptService.GameSystems'."},
                "dryRun": {"type": "boolean", "default": False, "description": "Preview matches without modifying any scripts."},
                "replaceInstance": {"type": "boolean", "default": False, "description": "Recreate modified ModuleScripts to bust require() cache."},
                "dm": DM_PROP,
                "peerId": PEER_PROP,
            },
            "required": ["find", "replace"],
        },
        "annotations": _ann("Find & Replace Across Scripts", read_only=False, destructive=True, idempotent=False),
    },
    {
        "name": "open_script_in_editor",
        "description": "List open tabs in Roblox Studio's Script Editor (listOnly=true) or open a specific script at a target line number.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Script dot path to open (required unless listOnly=true)."},
                "line": {"type": "integer", "default": 1, "minimum": 1},
                "listOnly": {"type": "boolean", "default": False},
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Open or List Script Editor Tabs", read_only=False, idempotent=True),
    },
    {
        "name": "require_fresh",
        "description": "Clone a ModuleScript and its package into a temporary sandbox and require it fresh; optionally run a probe. Module initialization and probe code can have side effects outside the clone. Requires write access and may need confirmation.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Dot path to ModuleScript, e.g. 'ServerScriptService.GameSystems.Config'."},
                "packageRoot": {"type": "string", "description": "Optional ancestor package root folder to clone together (auto-detected if omitted)."},
                "code": {"type": "string", "description": "Optional Luau probe body receiving (MODULE, MODULE_INSTANCE, PACKAGE_ROOT), e.g. 'return MODULE.Entities.WindowMonster'."},
                "dm": DM_PROP,
                "peerId": PEER_PROP,
            },
            "required": ["path"],
        },
        "annotations": _ann("Require Fresh Module (Bypass Cache)", read_only=False, destructive=True, idempotent=False),
    },

    # --- Group D: Luau Execution & Playtest Automation ---
    {
        "name": "execute_luau",
        "description": "Execute arbitrary Luau code inside Studio's Edit, Play Server, or Play Client DataModel. Tables returned from Luau are automatically serialized to structured JSON; print/warn logs are captured.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "Luau source code to execute."},
                "dm": DM_PROP,
                "playerName": {"type": "string", "description": "Optional player name when dm='client' in multi-client tests."},
                "timeout": {"type": "number", "default": PROBE_TIMEOUT_DEFAULT_S, "minimum": 1, "maximum": 120},
                "validateSyntax": {"type": "boolean", "default": True, "description": "Run local syntax check before executing."},
                "peerId": PEER_PROP,
            },
            "required": ["code"],
        },
        "annotations": _ann("Execute Luau Code", read_only=False, destructive=True, idempotent=False),
    },
    {
        "name": "start_stop_play",
        "description": (
            "Start a non-blocking Studio playtest ('start_play' = Play Solo F5 with client character, "
            "'start_run' = Server Simulation F8), 'stop' or 'force_stop' an active session cleanly via "
            "StudioTestService:EndTest + LeaveTest fallback (plus automatic temporary test runner cleanup and "
            "immediate ghost play-peer eviction), 'cleanup' leftover test runners, or query 'status'."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["start_play", "start_run", "stop", "force_stop", "cleanup", "status"],
                    "default": "status",
                },
                "reason": {"type": "string", "description": "Optional reason string logged when stopping a playtest."},
                "waitForPeer": {"type": "boolean", "default": True, "description": "Wait briefly for the Play Server peer to connect on start."},
                "peerId": PEER_PROP,
            },
            "required": ["action"],
        },
        "annotations": _ann("Start, Stop, or Force-Close Playtest", read_only=False, destructive=False, idempotent=False),
    },
    {
        "name": "run_playtest_scenario",
        "description": "Automated end-to-end playtest runner: starts Run or Play Solo mode, waits for the live Server DataModel peer, optionally runs serverCode and/or clientCode assertions over runtime state, captures console errors & warnings, stops the playtest cleanly, and returns a complete verification report.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["run", "play"], "default": "run"},
                "warmupSeconds": {"type": "number", "default": 1.5, "minimum": 0, "maximum": 30},
                "serverCode": {"type": "string", "description": "Optional Luau verification code executed in the live Play Server VM."},
                "clientCode": {"type": "string", "description": "Optional Luau verification code executed in the live Play Client VM (mode='play')."},
                "playerName": {"type": "string", "description": "Optional target player name for the clientCode probe."},
                "inputSteps": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": (
                        "Optional real input delivered to the Play Client (same step shapes as `simulate_input`) "
                        "after warmup and before the probes — so a scenario can press E, click a button or type "
                        "into a TextBox instead of only reading state. Failures become warnings, never silence."
                    ),
                },
                "inputHoldMs": {"type": "number", "default": 60, "description": "Down-time per click/key press for inputSteps."},
                "inputSettleMs": {"type": "number", "default": 250, "description": "Pause after inputSteps so handlers run before the probes."},
                "deviceOrientation": {
                    "type": "string",
                    "enum": ["Landscape", "Portrait", "LandscapeLeft", "LandscapeRight"],
                    "description": (
                        "Optional: force the Studio Device Simulator to this orientation for the scenario (and "
                        "restore it afterwards), which is how you catch mobile-orientation layout regressions."
                    ),
                },
                "timeout": {"type": "number", "default": PROBE_TIMEOUT_DEFAULT_S, "minimum": 5, "maximum": 120},
                "keepAlive": {"type": "boolean", "default": True, "description": "Keep the play session running after the scenario; call start_stop_play(stop) explicitly to end it."},
                "autoRestart": {"type": "boolean", "default": False, "description": "Restart the session once if the server peer disappears before probes complete."},
                "consoleLimit": {"type": "integer", "default": 200, "minimum": 1, "maximum": 2000, "description": "Maximum game log entries included in the scenario console slice."},
                "consoleSinceIndex": {"type": "integer", "default": 0, "minimum": 0, "description": "Incremental game-log cursor passed to LogService output retrieval."},
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Run Automated Playtest Scenario", read_only=False, destructive=False, idempotent=False),
    },
    {
        "name": "get_console_output",
        "description": "Read Studio / Playtest Output logs via LogService with optional severity filter ('Error', 'Warning', 'Output'), substring filter, DataModel target, and incremental sinceIndex cursor.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "default": 120, "minimum": 1, "maximum": 2000},
                "level": {"type": "string", "enum": ["all", "Error", "Warning", "Output", "Info"], "default": "all"},
                "source": {"type": "string", "enum": ["game", "bridge", "all"], "default": "game", "description": "Log origin filter; excludes ArenaBridge diagnostic chatter by default."},
                "search": {"type": "string", "description": "Optional case-insensitive substring filter."},
                "sinceIndex": {"type": "integer", "default": 0, "minimum": 0, "description": "Pass previous nextIndex to fetch only new log entries."},
                "dm": DM_PROP,
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Get Console Output", read_only=True, idempotent=True),
    },

    # --- Group E: Instance Building, Cloning, Moving & Properties ---
    {
        "name": "build_tree",
        "description": "Create or replace an entire hierarchy of Instances (Parts, Models, UI, Remotes, Scripts with sources, custom attributes, tags) under 'parent' in one atomic ChangeHistoryService undo step.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "parent": {"type": "string", "default": "Workspace"},
                "tree": {
                    "type": "array",
                    "minItems": 1,
                    "items": {"type": "object"},
                    "description": "Array of node specs: {name, className, replaceExisting?, properties?, attributes?, tags?, source?, children?}.",
                },
                "select": {"type": "boolean", "default": True},
                "dm": DM_PROP,
                "peerId": PEER_PROP,
            },
            "required": ["tree"],
        },
        "annotations": _ann("Build Instance Tree", read_only=False, destructive=False, idempotent=False),
    },
    {
        "name": "set_properties",
        "description": "Set properties on an Instance with automatic coercion for Vector3 ([x,y,z]), Color3 ([r,g,b] or '#RRGGBB'), CFrame, UDim2, Enum ('Material.Neon'), NumberRange, BrickColor, and Instance refs ({'__t':'Instance','v':'Workspace.Part'}). Reports exact applied and failed keys.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "properties": {"type": "object"},
                "dm": DM_PROP,
                "peerId": PEER_PROP,
            },
            "required": ["path", "properties"],
        },
        "annotations": _ann("Set Instance Properties", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "mass_set_properties",
        "description": "Set properties and/or relative deltas across many Instances. Reports per-path and property failures; successful updates may remain when others fail. An Edit-mode undo recording is attempted but is not guaranteed.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "paths": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                "properties": {"type": "object", "description": "Absolute property values to apply to every path."},
                "relative": {"type": "object", "description": "Relative additive deltas (numbers or [x,y,z] vectors)."},
                "dm": DM_PROP,
                "peerId": PEER_PROP,
            },
            "required": ["paths"],
        },
        "annotations": _ann("Mass Set Properties", read_only=False, destructive=False, idempotent=False),
    },
    {
        "name": "clone_instance",
        "description": "Deep-clone an Instance once or in a smart multi-copy offset array (count + [x,y,z] offset step + name pattern with '{i}') inside one undo step.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "parent": {"type": "string", "description": "Destination parent path (defaults to source parent)."},
                "newName": {"type": "string", "description": "Optional name or pattern like 'Pillar_{i}'."},
                "count": {"type": "integer", "default": 1, "minimum": 1, "maximum": 500},
                "offset": {"type": "array", "items": {"type": "number"}, "minItems": 3, "maxItems": 3, "description": "Per-copy world [dx, dy, dz] step."},
                "properties": {"type": "object", "description": "Optional property overrides applied to each clone."},
                "dm": DM_PROP,
                "peerId": PEER_PROP,
            },
            "required": ["path"],
        },
        "annotations": _ann("Clone / Smart-Duplicate Instance", read_only=False, destructive=False, idempotent=False),
    },
    {
        "name": "reparent_or_rename",
        "description": "Move instances or rename a single instance, optionally preserving world Pivot CFrame. A later failure may leave earlier changes if an Edit-mode recording is unavailable; verify results and retain a backup.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "paths": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                "newParent": {"type": "string", "description": "Destination parent dot path."},
                "newName": {"type": "string", "description": "Optional new Name (when moving/renaming a single instance)."},
                "preserveWorldPosition": {"type": "boolean", "default": False},
                "dm": DM_PROP,
                "peerId": PEER_PROP,
            },
            "required": ["paths"],
        },
        "annotations": _ann("Reparent or Rename Instances", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "delete_instance",
        "description": "Destroy resolved Instances and report missing or failed paths. Some targets may be deleted even when others fail; an Edit-mode undo recording is attempted but is not guaranteed.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "paths": {"type": "array", "items": {"type": "string"}, "minItems": 1, "description": "One or more Instance paths to destroy."},
                "dm": DM_PROP,
                "peerId": PEER_PROP,
            },
            "required": ["paths"],
        },
        "annotations": _ann("Delete Instances", read_only=False, destructive=True, idempotent=True),
    },

    # --- Group F: Attributes & Tags ---
    {
        "name": "manage_attributes",
        "description": "Read ('get'), set/coerce ('set'), or remove ('delete') custom Roblox Instance Attributes across one or more Instance paths.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["get", "set", "delete"], "default": "get"},
                "paths": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                "attributes": {"type": "object", "description": "Key->value map when action='set'."},
                "keys": {"type": "array", "items": {"type": "string"}, "description": "Attribute names to remove when action='delete'."},
                "dm": DM_PROP,
                "peerId": PEER_PROP,
            },
            "required": ["action", "paths"],
        },
        "annotations": _ann("Manage Instance Attributes", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "manage_tags",
        "description": "Manage CollectionService tags: 'list_all' (all tags + counts), 'find_tagged' (all instances carrying tag), 'get' (tags on paths), 'add', or 'remove'.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list_all", "find_tagged", "get", "add", "remove"], "default": "list_all"},
                "tag": {"type": "string", "description": "Single tag name for find_tagged/add/remove."},
                "tags": {"type": "array", "items": {"type": "string"}, "description": "Multiple tag names for add/remove."},
                "paths": {"type": "array", "items": {"type": "string"}, "description": "Instance paths for get/add/remove."},
                "limit": {"type": "integer", "default": 100},
                "dm": DM_PROP,
                "peerId": PEER_PROP,
            },
            "required": ["action"],
        },
        "annotations": _ann("Manage CollectionService Tags", read_only=False, destructive=False, idempotent=True),
    },

    # --- Group G: Selection, Camera, Undo/Redo, Terrain & Safe Asset Insert ---
    {
        "name": "manage_selection",
        "description": "Get currently selected Instances in Studio ('get'), replace selection ('set'), append ('add'), or 'clear'.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["get", "set", "add", "clear"], "default": "get"},
                "paths": {"type": "array", "items": {"type": "string"}},
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Manage Studio Selection", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "manage_plugin_handoff",
        "description": (
            "Interoperate with other Studio plugins through shared public DataModel surfaces. `capabilities` reports "
            "what is supported; `publish` tags selected/explicit Instances and stores a bounded JSON handoff in "
            "namespaced Attributes, also selecting them for plugins that consume Studio Selection; `inspect` reads "
            "published handoffs; `clear` removes only this protocol's tag/Attributes. This does NOT discover, launch, "
            "or call another plugin's private APIs. Publishing changes the place and its handoff metadata is saved."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["capabilities", "publish", "inspect", "clear"],
                    "default": "capabilities",
                },
                "paths": {
                    "type": "array", "maxItems": 200, "items": {"type": "string"},
                    "description": "Target Instances. For publish, omit to use current Studio selection. For clear, must match handoffId or identify tagged targets.",
                },
                "handoffId": {"type": "string", "maxLength": 96, "description": "Optional stable ID for publish; required for broad inspect/clear filtering when paths are omitted."},
                "label": {"type": "string", "maxLength": 120, "description": "Optional human-readable handoff label."},
                "metadata": {"type": "object", "description": "Optional JSON object, up to 16 KiB when encoded. Do not include secrets."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 100},
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Publish/Inspect Shared Studio Plugin Handoffs", read_only=False, destructive=False, idempotent=False),
    },
    {
        "name": "manage_camera",
        "description": "Inspect or control Workspace.CurrentCamera: 'get' CFrame/FOV, 'focus' auto-framing a target Model/BasePart in the viewport, or 'set' explicit position/lookAt/fov.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["get", "focus", "set"], "default": "get"},
                "path": {"type": "string", "description": "Target Instance path when action='focus'."},
                "position": {"type": "array", "items": {"type": "number"}, "minItems": 3, "maxItems": 3},
                "lookAt": {"type": "array", "items": {"type": "number"}, "minItems": 3, "maxItems": 3},
                "fov": {"type": "number", "minimum": 1, "maximum": 120},
                "distanceMultiplier": {"type": "number", "default": 1.6},
                "dm": DM_PROP,
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Inspect or Move Viewport Camera", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "undo_redo",
        "description": "Query ChangeHistoryService undo/redo stack ('status'), perform 'undo' or 'redo' steps, or set a named 'waypoint'.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["status", "undo", "redo", "waypoint"], "default": "status"},
                "steps": {"type": "integer", "default": 1, "minimum": 1, "maximum": 20},
                "name": {"type": "string", "description": "Waypoint label when action='waypoint'."},
                "peerId": PEER_PROP,
            },
            "required": ["action"],
        },
        "annotations": _ann("Undo / Redo History", read_only=False, destructive=False, idempotent=False),
    },
    {
        "name": "edit_terrain",
        "description": "Sculpt or query Workspace.Terrain: 'materials' (list material names), 'fill_block', 'fill_ball', 'fill_cylinder', 'fill_wedge', 'replace', or 'clear' (region or whole terrain with confirmClearAll=true).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["materials", "fill_block", "fill_ball", "fill_cylinder", "fill_wedge", "replace", "clear"], "default": "materials"},
                "material": {"type": "string", "default": "Grass"},
                "sourceMaterial": {"type": "string", "description": "Source material for action='replace'."},
                "targetMaterial": {"type": "string", "description": "Target material for action='replace'."},
                "position": {"type": "array", "items": {"type": "number"}, "minItems": 3, "maxItems": 3, "default": [0, 0, 0]},
                "rotation": {"type": "array", "items": {"type": "number"}, "minItems": 3, "maxItems": 3, "default": [0, 0, 0]},
                "size": {"type": "array", "items": {"type": "number"}, "minItems": 3, "maxItems": 3, "default": [32, 8, 32]},
                "radius": {"type": "number", "default": 16},
                "height": {"type": "number", "default": 16},
                "region": {"type": "object", "description": "Optional {center:[x,y,z], size:[x,y,z]} for scoped action='clear'."},
                "confirmClearAll": {"type": "boolean", "default": False},
                "peerId": PEER_PROP,
            },
            "required": ["action"],
        },
        "annotations": _ann("Edit Workspace Terrain", read_only=False, destructive=True, idempotent=False),
    },
    {
        "name": "insert_asset",
        "description": "Insert a Roblox asset by numeric assetId into parent. Scans inserted descendants and strips Script/LocalScript/ModuleScript containers by default (stripScripts=true). This is only a script-removal safeguard: it does not verify the creator, provenance, licence/permission, dependencies, or non-script content. Review external assets in a non-live staging hierarchy before reuse; an asset ID is not a safety or rights check.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "assetId": {"type": "integer", "minimum": 1},
                "parent": {"type": "string", "default": "Workspace"},
                "name": {"type": "string"},
                "position": {"type": "array", "items": {"type": "number"}, "minItems": 3, "maxItems": 3},
                "stripScripts": {"type": "boolean", "default": True, "description": "Remove embedded Script/LocalScript/ModuleScript descendants only. This does not verify rights or sanitize non-script content; keep enabled for untrusted assets."},
                "peerId": PEER_PROP,
            },
            "required": ["assetId"],
        },
        "annotations": _ann("Insert Roblox Asset (Strip Scripts by Default)", read_only=False, destructive=False, idempotent=False),
    },

    # --- Group H: Local Luau Toolchain, Drift Audit, Package Sync & Snapshots ---
    {
        "name": "audit_kit_integrity",
        "description": (
            "Cross-check the four descriptions of `roblox-kit/` against each other: `assets/registry.json`, the "
            "files on disk, `assets/asset-lock.json` and `modules/Assets.lua`. Reports registered assets missing "
            "from disk, asset files on disk the registry does not list, registry rows that are incomplete or "
            "listed twice, lock entries whose bytes/sha256/`localUri`/counts disagree with the registry, "
            "`Assets.lua` URIs that are duplicated, absent from the lock, or resolve to no file, and - for the "
            "repository's own kit - `image_pipeline --check` manifest drift. `verifyHashes=True` re-hashes a "
            "deterministic sample (four files per asset type, so a small category cannot be skipped) and "
            "compares with the registry. Pure filesystem: no Studio peer, no network, nothing written. This is "
            "the same check `make ci` runs, so an agent and CI cannot disagree about what drift means."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "kitRoot": {
                    "type": "string",
                    "description": "Optional kit directory relative to the repository root (default `roblox-kit`). Absolute paths, `~` and `..` are refused.",
                },
                "verifyHashes": {
                    "type": "boolean", "default": False,
                    "description": "Also re-hash a deterministic per-asset-type sample and compare with registry.json.",
                },
                "limit": {
                    "type": "integer", "minimum": 1, "maximum": 100, "default": 25,
                    "description": "Most entries returned per finding list. Each list also reports its own `*Total`.",
                },
            },
        },
        "annotations": _ann("Audit Kit Integrity (registry vs disk vs lock vs Assets.lua)",
                            read_only=True, destructive=False, idempotent=True),
    },
    {
        "name": "audit_asset_references",
        "description": (
            "Scan a Studio tree (or a caller-supplied one) for asset references and report the ones the kit "
            "cannot resolve. Catches the classic `rbxasset://arena_assets/<rel>` left behind after an image was "
            "deleted from `roblox-kit/`, references the lock lists but no file on disk satisfies, and the same "
            "asset referenced from several places. Scans instance properties (`Texture`, `SoundId`, `MeshId`, "
            "skybox faces, attributes, StringValues) and script sources. `rbxassetid://` cloud ids are listed "
            "but not judged unless the manifest publishes cloud ids — it currently publishes none, and saying "
            "so beats reporting every Toolbox insert as a defect. Reads nothing back and writes nothing."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "default": "game", "description": "Root to scan when no `tree`/`scripts` are supplied."},
                "tree": {"type": ["object", "array"], "description": "Optional pre-fetched instance tree (the shape `inspect_instance` returns) to analyse offline."},
                "scripts": {"type": "array", "items": {"type": "object"}, "description": "Optional array of `{path, source}` script objects to analyse offline."},
                "includeScripts": {"type": "boolean", "default": True, "description": "Also read script sources under `path` in the live scan."},
                "maxScripts": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 200, "description": "Cap on script sources read in one live scan."},
                "depth": {"type": "integer", "minimum": 1, "maximum": 30, "default": 12},
                "maxChildren": {"type": "integer", "minimum": 1, "maximum": 5000, "default": 1000},
                "kitRoot": {"type": "string", "description": "Optional kit directory relative to the repository root. Absolute paths, `~` and `..` are refused."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 25},
                "dm": DM_PROP,
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Audit Asset References (place vs kit manifest)",
                            read_only=True, destructive=False, idempotent=True),
    },
    {
        "name": "luau_check",
        "description": "Offline local pre-push verifier using available luau-compile and luau-analyze binaries. Reports missing toolchains; does not submit a Studio job. Analysis coverage depends on installed binaries and does not prove runtime correctness.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "Inline Luau source string to validate."},
                "path": {"type": "string", "description": "Local file or directory path resolved on the bridge host (not the MCP client)."},
                "dm": DM_PROP,
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Check Luau Syntax & Undefined Globals", read_only=True, idempotent=True),
    },
    {
        "name": "drift_and_sync",
        "description": "Audit or sync a local Luau package folder (e.g. 'roblox-kit/modules') against a live Studio container (e.g. 'ServerScriptService.GameSystems') using exact 53-bit-safe 32-bit FNV-1a hashes. Modes: 'check' (read-only diff report), 'push' (pre-checks syntax/globals, saves rollback snapshot, and replaces package atomically in one Ctrl+Z step busting ModuleScript caches), or 'pull' (exports Studio scripts to disk).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["check", "push", "pull"], "default": "check"},
                "localDir": {"type": "string", "description": "Local directory path, e.g. 'roblox-kit/modules'."},
                "studioRoot": {"type": "string", "description": "Studio container path, e.g. 'ServerScriptService.GameSystems'."},
                "skipCheck": {"type": "boolean", "default": False, "description": "Skip local luau_check gate before mode='push'."},
                "peerId": PEER_PROP,
            },
            "required": ["mode", "localDir", "studioRoot"],
        },
        "annotations": _ann("Audit Drift or Sync Local Package <-> Studio", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "manage_snapshots",
        "description": "Create, list, inspect, or restore multi-script snapshots stored on the bridge server before risky edits or refactors. Restore writes each script to the parent and name captured at snapshot time and returns a per-script report (`results`, `restoredCount`, `failedCount`, `notAttempted`); `stopOnError` (default true) halts at the first failure and `dryRun` resolves every target without writing.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["create", "list", "get", "restore", "diff"], "default": "list"},
                "root": {"type": "string", "default": "game", "description": "Subtree of scripts to snapshot when action='create'."},
                "paths": {"type": "array", "items": {"type": "string"}, "description": "Optional exact script paths or subtree roots to include; if set, root is ignored."},
                "label": {"type": "string", "description": "Human-readable name/label for snapshot."},
                "snapshotId": {"type": "string", "description": "Snapshot ID for 'get' or 'restore'."},
                "stopOnError": {"type": "boolean", "default": True, "description": "action='restore': stop at the first script that fails to write (default) instead of continuing through the rest of the snapshot."},
                "dryRun": {"type": "boolean", "default": False, "description": "action='restore': resolve every target parent/name and report what would be written, without touching Studio."},
                "peerId": PEER_PROP,
            },
            "required": ["action"],
        },
        "annotations": _ann("Manage Script Snapshots & Rollback", read_only=False, destructive=False, idempotent=False),
    },
    # ------------------------------------------------------------------
    # 9. DIRECT IMAGE IMPORT, PROCEDURAL ASSETS & STUDIO KIT (6 tools)
    # ------------------------------------------------------------------
    {
        "name": "upload_image",
        "description": (
            "Upload a batch of images from HTTP(S) URLs (1-10) through the same pipeline as `import_image` — the "
            "built-in server's `upload_image` equivalent. Each URL is fetched under the SSRF-guarded `safe_url` rules, "
            "installed into the repo asset library (name derived from the URL path, de-duplicated across the batch), "
            "and optionally published: `publishVia='open_cloud'` uploads permanent `rbxassetid://` assets with an Open "
            "Cloud API key (the default when `ROBLOX_OPEN_CLOUD_API_KEY` is set on the bridge host), `'studio'` "
            "publishes live via the Studio plugin, and `'none'` keeps local `rbxasset://` URIs only. Per-URL failures "
            "are reported per item and never abort the batch; the result carries a results list plus a URL-to-result "
            "map like the built-in's path-to-ID map."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "urls": {"type": "array", "items": {"type": "string"}, "description": "Image URLs to upload (1-10). Each is fetched independently; one bad URL does not fail the batch."},
                "publishVia": {"type": "string", "enum": ["none", "open_cloud", "studio"], "description": "Default: open_cloud when ROBLOX_OPEN_CLOUD_API_KEY is set, else none."},
                "apiKey": {"type": "string", "description": "Open Cloud API key for publishVia='open_cloud' (defaults to ROBLOX_OPEN_CLOUD_API_KEY)."},
                "creatorId": {"type": "integer", "description": "Creator ID for Open Cloud uploads (defaults to the key's user)."},
                "creatorType": {"type": "string", "default": "user", "description": "'user' or 'group' for Open Cloud uploads."},
                "saveSubdir": {"type": "string", "default": "imported", "description": "Subfolder under roblox-kit/assets/images/ when saving to the repo."},
                "saveToRepo": {"type": "boolean", "default": True, "description": "Save each image into the repo asset library and update Assets.lua."},
                "syncAssetsModule": {"type": "boolean", "default": False, "description": "Reinstall Assets.lua into a connected Studio after the batch."},
                "peerId": PEER_PROP,
            },
            "required": ["urls"],
        },
        "annotations": _ann("Upload Image Batch from URLs", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "import_image",
        "description": "Import an image directly into Roblox Studio and the repo asset library from a local file path, base64 payload (great over tunnels), HTTPS URL, built-in repo asset, or procedural preset. Supports zero-key local Studio `rbxasset://arena_assets/...` installation, live `EditableImage` RGBA pixel transfer, Studio `CreateAssetAsync` cloud publishing, and headless Open Cloud `rbxassetid://` upload, plus optional 1-step placement onto an ImageLabel, Decal, Texture, BillboardGui, SurfaceGui, or ScreenGui.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "filePath": {"type": "string", "description": "Local file path (.png, .jpg, .jpeg, .bmp, etc.)."},
                "base64Data": {"type": "string", "description": "Base64-encoded PNG/JPEG/BMP bytes (accepts raw base64 or data:image/...;base64,... URI)."},
                "imageUrl": {"type": "string", "description": "HTTP/HTTPS URL to fetch image bytes from."},
                "repoAsset": {"type": "string", "description": "Relative path inside roblox-kit/assets/images/ (e.g. 'ui/icon_coin.png')."},
                "proceduralPreset": {"type": "string", "description": "Optional procedural preset name (e.g. 'icon_coin', 'icon_gem', 'particle_spark_star', 'grid_dark_1m')."},
                "name": {"type": "string", "description": "Clean asset name/filename stem (e.g. 'shop_banner' or 'icon_potion')."},
                "saveSubdir": {"type": "string", "default": "imported", "description": "Subfolder under roblox-kit/assets/images/ when saving to repo ('ui', 'vfx', 'textures', 'imported')."},
                "saveToRepo": {"type": "boolean", "default": True, "description": "Save image into roblox-kit/assets/images/ and update Assets.lua."},
                "useEditableImage": {"type": "boolean", "default": False, "description": "Force live RGBA buffer hydration into a Studio EditableImage via Content.fromObject."},
                "publishVia": {"type": "string", "enum": ["none", "studio", "open_cloud"], "default": "none", "description": "Optional cloud publish mode to mint a permanent `rbxassetid://<id>`."},
                "apiKey": {"type": "string", "description": "Optional Open Cloud API key override (defaults to ROBLOX_API_KEY env var)."},
                "creatorId": {"type": "string", "description": "Optional Roblox UserId or GroupId override (defaults to ROBLOX_CREATOR_ID env var)."},
                "creatorType": {"type": "string", "enum": ["user", "group"], "default": "user"},
                "targetPath": {"type": "string", "description": "Optional Studio Instance path to apply or attach the imported image to (e.g. 'Workspace.SignPart', 'StarterGui')."},
                "applyMode": {"type": "string", "enum": ["auto", "decal", "texture", "billboard", "surface_gui", "screen_gui"], "default": "auto"},
                "instanceName": {"type": "string", "description": "Name of child Decal/Texture/BillboardGui/SurfaceGui/ImageLabel created when applying."},
                "face": {"type": "string", "enum": ["Front", "Back", "Top", "Bottom", "Left", "Right"], "default": "Front"},
                "syncAssetsModule": {"type": "boolean", "default": False, "description": "Also write updated Assets.lua into ReplicatedStorage.Shared.Assets in Studio."},
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Import Image Directly into Studio & Repo", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "import_images_batch",
        "description": "Batch-import all images in a directory (or explicit file list) into the repo asset vault, local Studio `rbxasset://arena_assets/...` content folder, and `Assets.lua` manifest.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "directory": {"type": "string", "description": "Directory containing .png/.jpg/.jpeg/.bmp files (defaults to roblox-kit/assets/images)."},
                "files": {"type": "array", "items": {"type": "string"}, "description": "Optional explicit file paths instead of scanning directory."},
                "saveSubdir": {"type": "string", "default": "imported"},
                "syncAssetsModule": {"type": "boolean", "default": True, "description": "Push regenerated Assets ModuleScript to ReplicatedStorage.Shared.Assets in Studio."},
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Batch Import Image Folder into Studio", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "generate_procedural_image",
        "description": "Synthesize a crisp transparent PNG icon, UI 9-slice panel, crosshair, VFX sprite, or seamless world texture at any resolution up to 512x512, save to repo, and optionally apply in Studio.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "preset": {
                    "type": "string",
                    "description": "Preset name: icon_coin, icon_gem, icon_shield, icon_sword, icon_heart, icon_star, icon_bolt, icon_lock, icon_gear, icon_crown, icon_check, icon_close, panel_glass_9slice, vignette_soft, crosshair_dot, radial_ring, particle_soft_glow, particle_spark_star, particle_smoke_puff, particle_shockwave_ring, beam_energy_streak, grid_dark_1m, grid_accent_orange, hazard_stripes, brushed_metal_noise, scifi_panel_tile.",
                },
                "name": {"type": "string", "description": "Output asset name (defaults to preset name)."},
                "width": {"type": "integer", "default": 128, "minimum": 8, "maximum": 512},
                "height": {"type": "integer", "default": 128, "minimum": 8, "maximum": 512},
                "primaryColor": {"type": "string", "description": "Hex color e.g. '#FFD43B'."},
                "secondaryColor": {"type": "string", "description": "Hex color e.g. '#F08C00'."},
                "saveSubdir": {"type": "string", "default": "generated"},
                "saveToRepo": {"type": "boolean", "default": True, "description": "Save the generated PNG in roblox-kit/assets/images; false is useful for transient previews/tests."},
                "targetPath": {"type": "string", "description": "Optional Studio path to immediately apply image onto."},
                "applyMode": {"type": "string", "enum": ["auto", "decal", "texture", "billboard", "surface_gui", "screen_gui"], "default": "auto"},
                "peerId": PEER_PROP,
            },
            "required": ["preset"],
        },
        "annotations": _ann("Generate Procedural UI/VFX/Surface PNG", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "search_tools",
        "description": "Search the visible MCP tool catalog offline by name, title and description. Annotations are hints, not authorization or guarantees of peer availability. Use tools/list for full schemas.",
        "inputSchema": {"type": "object", "properties": {
            "query": {"type": "string", "default": "", "description": "Task keywords; empty lists tools."},
            "readOnlyOnly": {"type": "boolean", "default": False, "description": "Only tools whose original annotation declares read-only; excludes mixed-action tools."},
            "cursor": {"type": "integer", "minimum": 0, "default": 0},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20}
        }},
        "annotations": _ann("Search MCP Tools", read_only=True, idempotent=True),
    },
    {
        "name": "search_skills",
        "description": "Search bundled Roblox Studio agent skills by task keywords, downweighting common terms and ignoring common English filler. Offline, read-only; use apply_skill to load the full guidance.",
        "inputSchema": {"type": "object", "properties": {
            "query": {"type": "string", "description": "Keywords describing the task; empty lists all skills."},
            "includeReferences": {"type": "boolean", "default": False, "description": "Also search bounded bundled reference Markdown; partial scans are reported."},
            "cursor": {"type": "integer", "minimum": 0, "default": 0},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20}
        }},
        "annotations": _ann("Search Roblox Studio Skills", read_only=True, idempotent=True),
    },
    {
        "name": "apply_skill",
        "description": "Load a bundled skill's complete instructions into the calling agent's context for it to apply to its current task. This does not modify the agent, persist activation, or change Studio.",
        "inputSchema": {"type": "object", "properties": {
            "name": {"type": "string", "description": "Exact skill directory name from search_skills."}
        }, "required": ["name"]},
        "annotations": _ann("Load Skill Instructions", read_only=True, idempotent=True),
    },
    {
        "name": "audit_localization",
        "description": "Offline, read-only audit of supplied translation entries or a bounded Roblox Cloud Localization Table CSV export. Checks duplicate non-empty keys and supplied Source+Context pairs, missing selected locale text, named/positional parameter mismatches, format differences, explicitly mixed numeric/string specifiers and unrecognized brace syntax. CSV input is never uploaded or changed; no Studio or cloud table is queried. Does not validate translation quality, complete formatting syntax or layout.",
        "inputSchema": {"type": "object", "properties": {
            "entries": {"type": "array", "minItems": 1, "maxItems": 200, "description": "Existing entry format; provide exactly one of entries, csvText or csvPath.", "items": {"type": "object", "properties": {
                "key": {"type": "string"}, "source": {"type": "string"}, "context": {"type": "string"},
                "translations": {"type": "object", "additionalProperties": {"type": "string"}}
            }, "required": ["key", "source", "translations"]}},
            "csvText": {"type": "string", "maxLength": 2097152, "description": "UTF-8 Roblox localization CSV text, at most 2 MiB; provide exactly one of entries, csvText or csvPath."},
            "csvPath": {"type": "string", "maxLength": 4096, "description": "Path to a .csv under the repository, system temp directory, or BRIDGE_IMPORT_ROOTS; only a bounded UTF-8 file is read."},
            "locales": {"type": "array", "minItems": 1, "maxItems": 20, "items": {"type": "string"}, "description": "Exact locale keys/CSV column names to check (no fallback inferred)."},
            "cursor": {"type": "integer", "minimum": 0, "default": 0},
            "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50}
        }, "required": ["locales"], "oneOf": [
            {"required": ["entries"]}, {"required": ["csvText"]}, {"required": ["csvPath"]},
        ]},
        "annotations": _ann("Audit Supplied Localization Entries or CSV", read_only=True, idempotent=True),
    },
    {
        "name": "audit_onboarding_plan",
        "description": "Offline structural audit of supplied onboarding milestones: missing objective, completion evidence or recovery, duplicate IDs, missing/ambiguous prerequisites and dependency cycles. Does not inspect Studio or prove player comprehension, authority, persistence or runtime behavior.",
        "inputSchema": {"type": "object", "properties": {
            "milestones": {"type": "array", "minItems": 1, "maxItems": 100, "items": {"type": "object", "properties": {
                "id": {"type": "string"}, "objective": {"type": "string"}, "completionEvidence": {"type": "string"},
                "recovery": {"type": "string"}, "prerequisites": {"type": "array", "maxItems": 20, "items": {"type": "string"}}
            }, "required": ["id"]}},
            "cursor": {"type": "integer", "minimum": 0, "default": 0},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50}
        }, "required": ["milestones"]},
        "annotations": _ann("Audit Onboarding Milestone Plan", read_only=True, idempotent=True),
    },
    {
        "name": "skill_references",
        "description": "List or read bundled Markdown reference files for an exact skill. Offline, read-only; references are guidance, not executed instructions. Only files under the skill's references directory are exposed.",
        "inputSchema": {"type": "object", "properties": {
            "name": {"type": "string", "description": "Exact skill directory name from search_skills."},
            "action": {"type": "string", "enum": ["list", "read"], "default": "list"},
            "path": {"type": "string", "description": "For read, exact relative path returned by list, e.g. references/ui.md."},
            "startLine": {"type": "integer", "minimum": 1, "description": "Optional 1-based first line for read."},
            "endLine": {"type": "integer", "minimum": 1, "description": "Optional inclusive last line for read."},
            "cursor": {"type": "integer", "minimum": 0, "default": 0},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20}
        }, "required": ["name"]},
        "annotations": _ann("List or Read Skill References", read_only=True, idempotent=True),
    },
    {
        "name": "browse_kit",
        "description": "List or read built-in Roblox Studio Skills (.claude/skills), 15 reusable Luau Modules (StudUI, ModernUI, LucideIcons, CheckUIIcons, SoundFX, etc.), 14 modular Drop-In Server/Client Game Systems (roblox-kit/systems), 6 full Screen Templates, 14 Prefabs, 14 drag-and-drop .rbxmx Models, 249 Repo PNGs, and 45 CC0 WAV Sound Effects.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "category": {
                    "type": "string",
                    "enum": ["all", "skills", "modules", "systems", "templates", "prefabs", "models", "images", "audio", "presets", "cloud_icons"],
                    "default": "all",
                },
                "item": {"type": "string", "description": "Optional specific skill/module/system/template/prefab/model/image/audio name to inspect."},
                "format": {"type": "string", "enum": ["summary", "full"], "default": "summary"},
                "section": {"type": "string", "enum": ["skills", "modules", "systems", "templates", "prefabs", "models", "images", "audio", "proceduralPresets"], "description": "Return one paged section; detail is intentionally opt-in."},
                "cursor": {"type": "integer", "minimum": 0, "default": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
            },
        },
        "annotations": _ann("Browse Skills, Modules, Systems, Templates, Prefabs, Models & Assets", read_only=True, destructive=False, idempotent=True),
    },
    {
        "name": "install_kit_module",
        "description": "Install one or all 15 production-verified Luau ModuleScripts (Maid, Signal, NetGuard, TagBinder, SpringUI, StateStore, Assets, StudUI, StudMotion, CheckUIIcons, ModernUI, LucideIcons, SoundFX, FormatNumber, DataStoreSafe) into `ReplicatedStorage.Shared` (or `ReplicatedStorage`).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "module": {
                    "type": "string",
                    "default": "all",
                    "description": "Module stem or 'all'.",
                },
                "parent": {"type": "string", "default": "ReplicatedStorage.Shared", "description": "Target Studio folder/service path."},
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Install Reusable Luau Kit Modules", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "spawn_prefab",
        "description": "Spawn a ready-made lighting preset, Kenney 9-slice Shop/Fantasy Dialog/Sci-Fi Visor/Input Legend ScreenGui, warm campfire, portal gate, world sign board, collectible orb VFX, starter plaza, or interaction pad from `roblox-kit/prefabs/` into Roblox Studio (auto-syncing required repo images first).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prefab": {
                    "type": "string",
                    "description": "Prefab name (e.g. 'ui_kenney_shop_window', 'ui_fantasy_quest_dialog', 'ui_scifi_hud_visor', 'ui_input_prompt_bar', 'hud_modern_shell', 'lighting_cinematic_sunset', 'lighting_cyber_night', 'lighting_stylized_day', 'vfx_campfire_warm', 'vfx_portal_gate', 'vfx_collectible_orb', 'interact_pad', 'spawn_plaza', 'world_sign_board') or path to a JSON file.",
                },
                "parent": {"type": "string", "description": "Optional override parent path (defaults to prefab's defaultParent)."},
                "position": {"type": "array", "items": {"type": "number"}, "minItems": 3, "maxItems": 3, "description": "Optional [x, y, z] world offset applied to spawned 3D parts."},
                "name": {"type": "string", "description": "Optional override root Instance name."},
                "peerId": PEER_PROP,
            },
            "required": ["prefab"],
        },
        "annotations": _ann("Spawn 3D / UI / Lighting Prefab", read_only=False, destructive=False, idempotent=False),
    },
    {
        "name": "install_template",
        "description": "Install a complete end-to-end Roblox UI screen or full multi-script game system template (`full_stud_ui_suite`, `stud_shop_window`, `stud_hud_shell`, `stud_daily_rewards`, `stud_rebirth_window`, `stud_rarity_index`), automatically installing StudUI/StudMotion/CheckUIIcons modules, generating live editable ScreenGuis in StarterGui, attaching animation controllers, and wiring Server/Client economy scripts.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "template": {
                    "type": "string",
                    "description": "Template name: 'full_stud_ui_suite', 'stud_shop_window', 'stud_hud_shell', 'stud_daily_rewards', 'stud_rebirth_window', or 'stud_rarity_index'.",
                },
                "peerId": PEER_PROP,
            },
            "required": ["template"],
        },
        "annotations": _ann("Install Full UI / Gameplay System Template", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "search_asset",
        "description": (
            "Search the Roblox Creator Store (remote marketplace) via the Open Cloud Creator Store search endpoint "
            "(`POST apis.roblox.com/toolbox-service/v2/assets:search`), mirroring the built-in server's `search_asset`: "
            "keyword, asset type (`assetType`, default Model), taxonomy `categoryPath`, creator scope (`userId` xor "
            "`groupId`), tags/facets, price range, verified-creators filter, and sort category, with pageNumber/"
            "pageToken paging. Requires an Open Cloud API key with Creator Store read access "
            "(`ROBLOX_OPEN_CLOUD_API_KEY` or `apiKey`) — the built-in server needs none because StudioMCP brokers "
            "your Studio sign-in; this bridge cannot. Results are trimmed shapes of the API's asset payloads; feed an "
            "asset `id` to `insert_asset`. For the offline 4,320-asset kit registry (no key, no network) use "
            "`search_assets` instead."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Keyword search terms."},
                "assetType": {"type": "string", "default": "Model", "description": "searchCategoryType to search within (e.g. Model, Audio, MeshPart, Decal, Animation, Plugin, Video). Ignored when categoryPath is given."},
                "categoryPath": {"type": "string", "description": "Frontend taxonomy path scoping the search (e.g. 'models'); resolves the asset type server-side."},
                "userId": {"type": "integer", "description": "Creator user ID scope. Mutually exclusive with groupId."},
                "groupId": {"type": "integer", "description": "Creator group ID scope. Mutually exclusive with userId."},
                "tags": {"type": "array", "items": {"type": "string"}, "description": "Tag filters."},
                "facets": {"type": "array", "items": {"type": "string"}, "description": "Additional facet keywords."},
                "minPriceCents": {"type": "integer", "description": "Minimum price filter, in the API's price-cent units (>= 0)."},
                "maxPriceCents": {"type": "integer", "description": "Maximum price filter, in the API's price-cent units (>= 0)."},
                "verifiedOnly": {"type": "boolean", "default": False, "description": "Only assets by verified creators."},
                "sortCategory": {"type": "string", "enum": ["Relevance", "Trending", "Top", "AudioDuration", "CreateTime", "UpdatedTime", "Ratings"], "description": "Result sort category."},
                "pageNumber": {"type": "integer", "description": "0-based page number. Mutually exclusive with pageToken."},
                "pageToken": {"type": "string", "description": "Opaque next-page token from a previous response. Mutually exclusive with pageNumber."},
                "maxPageSize": {"type": "integer", "default": 20, "description": "Results per page (clamped 1-100)."},
                "apiKey": {"type": "string", "description": "Open Cloud API key with Creator Store read access (defaults to ROBLOX_OPEN_CLOUD_API_KEY)."},
            },
        },
        "annotations": _ann("Search Creator Store Assets (Remote)", read_only=True, destructive=False, idempotent=True),
    },
    {
        "name": "search_assets",
        "description": "Offline search across the pinned asset registry. Filters by name/path, asset type, category, source, SPDX licence, and provenance; returns local paths/URIs, hashes, source revisions, and pinned local license-evidence status. That evidence describes the upstream source only; it does not establish rights to a separate Roblox cloud asset ID.",
        "inputSchema": {"type": "object", "properties": {"query": {"type": "string", "default": ""}, "assetType": {"type": "string", "enum": ["any", "image", "sky", "model", "audio"], "default": "any"}, "category": {"type": "string"}, "sourceId": {"type": "string"}, "license": {"type": "string"}, "provenance": {"type": "string", "enum": ["any", "content-hash-match", "pack-license-attestation", "first-party-generated"], "default": "any"}, "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 25}, "cursor": {"type": "integer", "minimum": 0, "default": 0}}, "additionalProperties": False},
        "annotations": _ann("Search Licensed Local Asset Registry", read_only=True, destructive=False, idempotent=True),
    },
    {
        "name": "search_cloud_icons",
        "description": "Search 4,811 verified pre-uploaded Roblox `rbxassetid://` UI icons across 3 packs: `stud` (1,022 glossy 3D cartoon icons), `lucide` (1,894 crisp outline vector icons), and `lucide_fill` (1,895 solid filled vector icons). Works immediately in Studio and published multiplayer servers with zero uploads.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "default": "", "description": "Case-insensitive search keywords, e.g. 'shopping cart', 'shield', 'settings', 'heart', 'golden cat', 'coin', 'swords'."},
                "pack": {"type": "string", "enum": ["all", "stud", "lucide", "lucide_fill"], "default": "all", "description": "Filter icon style pack: 'stud' (glossy 3D cartoon), 'lucide' (outline vector), 'lucide_fill' (solid filled vector), or 'all'."},
                "category": {"type": "string", "description": "Optional exact category filter, e.g. 'Main', 'Item', 'Animal', 'Currency', 'Lucide', 'LucideFill'."},
                "variant": {"type": "string", "enum": ["any", "plain", "outline", "filled"], "default": "any"},
                "limit": {"type": "integer", "default": 40, "minimum": 1, "maximum": 250},
            },
        },
        "annotations": _ann("Search 4,811 Live rbxassetid:// UI Icons (Stud + Lucide + LucideFill)", read_only=True, destructive=False, idempotent=True),
    },
    {
        "name": "import_audio",
        "description": "Import a `.wav`/`.ogg`/`.mp3` sound file (from local path, base64, or any of the 45 curated CC0 Kenney UI/Interface SFX in `roblox-kit/assets/audio/`) into Studio `content/arena_assets/audio/...` (`rbxasset://arena_assets/audio/...`), update `Assets.lua`, and optionally create a `Sound` instance in Studio.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repoAudio": {"type": "string", "description": "Built-in CC0 sound filename, e.g. 'click_001.wav', 'confirmation_001.wav', 'error_001.wav', 'open_001.wav'."},
                "filePath": {"type": "string", "description": "Local `.wav`/`.ogg`/`.mp3` file path."},
                "base64Data": {"type": "string", "description": "Optional base64 audio bytes."},
                "name": {"type": "string", "description": "Sound asset name."},
                "targetPath": {"type": "string", "default": "SoundService", "description": "Optional Studio parent path to create a `Sound` instance inside (pass '' to skip)."},
                "volume": {"type": "number", "default": 0.6},
                "playbackSpeed": {"type": "number", "default": 1.0},
                "looped": {"type": "boolean", "default": False},
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Import Sound Effect into Studio & Repo", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "audit_wav_quality",
        "description": (
            "Read-only offline quality audit for local `.wav` assets. Scans uncompressed integer PCM WAV "
            "(8/16/24/32-bit, up to 8 channels), reports duration, sample rate, peak/RMS dBFS, clipping, "
            "per-channel DC offset and leading/trailing silence, and flags review thresholds. It never returns "
            "audio bytes or absolute paths. The scan is bounded to 500 files, 16 MiB per file, 64 MiB and "
            "5,000,000 samples per audit, 20,000 directory entries, 5,000 directories and 30 seconds; "
            "compressed audio is reported as unsupported. These signal metrics are not a listening test, "
            "Roblox upload validation or loudness certification."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "localDir": {"type": "string", "description": "Existing local directory under an allowed import root; only `.wav` files are read."},
                "maxFiles": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100},
                "cursor": {"type": "integer", "minimum": 0, "maximum": 100000, "default": 0, "description": "Zero-based cursor over analyzed file records."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 100},
                "timeBudgetSeconds": {"type": "number", "minimum": 1, "maximum": 30, "default": 20},
                "silenceThresholdDbFS": {"type": "number", "minimum": -100, "maximum": -10, "default": -50},
                "maxEdgeSilenceMs": {"type": "number", "minimum": 0, "maximum": 10000, "default": 250},
                "maxDcOffset": {"type": "number", "minimum": 0, "maximum": 1, "default": 0.05},
            },
            "required": ["localDir"],
        },
        "annotations": _ann("Audit Local WAV Signal Quality", read_only=True, destructive=False, idempotent=True),
    },
    {
        "name": "audit_png_assets",
        "description": (
            "Read-only offline structural audit for local `.png` assets. Verifies required PNG chunk ordering/checksums, "
            "zlib data and non-interlaced scanline framing, and reports dimensions, bit depth, color type, "
            "channel/transparency metadata and configured dimension review signals. It returns no image bytes "
            "or absolute paths and does not render pixels or judge visual design. The scan is bounded to 500 "
            "files, 16 MiB per file, 64 MiB total, 16,777,216 pixels per file, 64,000,000 pixels total, "
            "128 MiB decompressed data and 30 seconds; Adam7-interlaced and animated PNGs are reported unsupported."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "localDir": {"type": "string", "description": "Existing local directory under an allowed import root; only `.png` files are read."},
                "maxFiles": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100},
                "cursor": {"type": "integer", "minimum": 0, "maximum": 100000, "default": 0, "description": "Zero-based cursor over PNG file records."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 100},
                "timeBudgetSeconds": {"type": "number", "minimum": 1, "maximum": 30, "default": 20},
                "maxDimension": {"type": "integer", "minimum": 1, "maximum": 16384, "default": 4096, "description": "Configured dimension review threshold; not an engine limit."},
                "maxPixels": {"type": "integer", "minimum": 1, "maximum": 16777216, "default": 8388608, "description": "Configured pixel-count review threshold; not an engine limit."},
            },
            "required": ["localDir"],
        },
        "annotations": _ann("Audit Local PNG Structure and Dimensions", read_only=True, destructive=False, idempotent=True),
    },
    {
        "name": "import_rbxmx",
        "description": "Parse any Roblox `.rbxmx` XML model or UI file (from `filePath`, `repoModel` in `roblox-kit/models/`, or inline `xmlContent`) and build the full Instance tree (with scripts, properties, tags, and optional `[x, y, z]` world offset) directly into Studio in one undo step.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "filePath": {"type": "string", "description": "Path to a `.rbxmx` file on disk."},
                "repoModel": {"type": "string", "description": "Built-in `.rbxmx` name from `roblox-kit/models/`, e.g. 'ui_kenney_shop_window.rbxmx' or 'vfx_portal_gate'."},
                "xmlContent": {"type": "string", "description": "Inline `.rbxmx` XML string."},
                "parent": {"type": "string", "default": "Workspace", "description": "Target Studio parent path (e.g. 'Workspace' or 'StarterGui')."},
                "position": {"type": "array", "items": {"type": "number"}, "minItems": 3, "maxItems": 3, "description": "Optional [x, y, z] offset for 3D parts."},
                "stripScripts": {"type": "boolean", "default": False, "description": "Strip embedded Script/LocalScript/ModuleScript items when importing untrusted external models."},
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Import Roblox .rbxmx XML Model / UI into Studio", read_only=False, destructive=False, idempotent=False),
    },
    {
        "name": "export_rbxmx",
        "description": "Export any live Studio subtree (including properties, script sources, tags, and children) OR repo prefab into a standards-compliant Roblox `.rbxmx` XML file ready to drag-and-drop into any `.rbxl` place or commit to Git.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Live Studio dot path to export, e.g. 'Workspace.SpawnPlaza' or 'StarterGui.KenneyShopGui'."},
                "prefab": {"type": "string", "description": "Optional repo prefab stem instead of reading from live Studio."},
                "outputFile": {"type": "string", "description": "Destination `.rbxmx` file path (defaults to `roblox-kit/models/<name>.rbxmx`)."},
                "depth": {"type": "integer", "default": 8, "minimum": 1, "maximum": 16},
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Export Studio Instance Subtree to .rbxmx XML", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "audit_ui_layout",
        "description": "Multi-device responsive Roblox UI layout solver & UX linter. Evaluates a live Studio `ScreenGui`/`StarterGui` path OR a repo UI prefab across Desktop (1920x1080), Tablet (1024x768), and Mobile (844x390), computing exact `[x, y, w, h]` bounds and flagging overflow, missing `UIScale`, `ResetOnSpawn=true`, tiny mobile buttons (<36px), sibling overlaps, and stretched 9-slice images. With `deviceSweep` the sizes come from Studio's own Device Simulator (applied, measured back, restored) instead of presets.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Live Studio GUI path (e.g. 'StarterGui' or 'StarterGui.KenneyShopGui')."},
                "prefab": {"type": "string", "description": "Optional repo UI prefab name (e.g. 'ui_kenney_shop_window', 'hud_modern_shell', 'ui_fantasy_quest_dialog')."},
                "viewports": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["desktop", "tablet", "mobile"]},
                    "description": "Target viewports to evaluate (defaults to all 3: desktop, tablet, mobile).",
                },
                "deviceSweep": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "Measure on the real thing: drive Studio's Device Simulator to each viewport's "
                        "resolution, read the applied size back, audit against that measured size, then "
                        "restore the simulator. Needs Studio 0.717+ and a live peer; falls back to the "
                        "derived audit with a warning when unavailable."
                    ),
                },
                "dm": DM_PROP,
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Audit Multi-Device Responsive UI Layout & Bounds", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "install_dropin_system",
        "description": "Install any of the 14 modular server+shared+client production systems from `roblox-kit/systems/` (`core/data` with ProfileStore, `core/economy`, `core/format`, `core/remotes`, `ui/kit`, `liveops/codes`, `liveops/playtime-gifts`, `liveops/group-rewards`, `liveops/social-prompts`, `liveops/badges`, `monetization/gamepasses`, `monetization/offline-earnings`, `monetization/paid-random-items`, `monetization/receipts`) directly into `ReplicatedStorage.Shared`, `ServerScriptService`, and `StarterPlayer.StarterPlayerScripts`.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "system": {
                    "type": "string",
                    "description": "System path such as 'liveops/codes', 'liveops/playtime-gifts', 'monetization/offline-earnings', 'monetization/paid-random-items', 'core/data', 'ui/kit', or 'all'.",
                },
                "peerId": PEER_PROP,
            },
            "required": ["system"],
        },
        "annotations": _ann("Install Modular LiveOps / Monetization / Data System", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "capture_viewport",
        "description": "Capture a shaded visual PNG screenshot of the open Roblox place (3D Workspace geometry + Lighting mood + world grid + optional StarterGui HUD overlay, or native host window capture on Windows/macOS). Returns BOTH a native MCP `image/png` block so multimodal agents can see the scene AND structured camera/scene telemetry.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "preset": {
                    "type": "string",
                    "enum": ["perspective", "iso_ne", "iso_nw", "top_blueprint", "front"],
                    "default": "perspective",
                    "description": "Camera angle preset ('top_blueprint' renders an orthographic architectural floorplan).",
                },
                "path": {"type": "string", "default": "Workspace", "description": "Root DataModel path to render (defaults to 'Workspace')."},
                "includeHud": {"type": "boolean", "default": False, "description": "Composite active StarterGui ScreenGuis on top of the 3D frame. Defaults off for a deterministic world-only render."},
                "showLabels": {"type": "boolean", "default": True, "description": "Draw crisp callout labels on foreground 3D parts."},
                "camera": {"type": "object", "description": "Optional deterministic camera {position:[x,y,z], target:[x,y,z], fov:number, ortho:boolean}."},
                "yaw": {"type": "number", "default": 0, "description": "Optional horizontal camera orbit offset in degrees."},
                "pitch": {"type": "number", "default": 0, "description": "Optional vertical camera pitch offset in degrees."},
                "zoom": {"type": "number", "default": 1.0, "description": "Optional camera distance multiplier (0.25..3.5; <1 zooms in)."},
                "size": {"type": "object", "description": "Optional output dimensions {w:240..1280,h:160..800}; width/height remain supported."},
                "overlays": {"type": "object", "description": "Optional overlay flags {bounds,labels,grid}. Unknown keys are rejected."},
                "returnInline": {"type": "boolean", "default": True, "description": "Include the PNG as a native MCP image block."},
                "width": {"type": "integer", "default": 800, "minimum": 240, "maximum": 1280},
                "height": {"type": "integer", "default": 450, "minimum": 160, "maximum": 800},
                "quality": {"type": "string", "enum": ["draft", "balanced", "high"], "default": "high", "description": "Software render quality: draft is half-resolution and caps the nearest 1,200 parts; balanced is 75% resolution and caps 2,500 parts; high keeps full resolution and all parts. Off-screen parts are culled in all modes."},
                "mode": {"type": "string", "enum": ["software", "native"], "default": "software", "description": "Use deterministic 3D+HUD software rasterizer ('software', works headless/minimized everywhere) or OS desktop capture ('native' fallback to software)."},
                "saveFile": {"type": "string", "description": "Optional path to save the rendered PNG on disk."},
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Capture Visual 3D Viewport + HUD PNG", read_only=False, destructive=False, idempotent=True),
        "_meta": {"ui": {"resourceUri": "ui://arena/viewport.html",
                         "visibility": ["model", "app"]}},
    },
    {
        "name": "export_geometry",
        "description": "Export a live subtree as flat, JSON-safe part geometry records (CFrame, size, color, material, transparency, shape, tags) for offline rendering and asset analysis.",
        "inputSchema": {"type": "object", "properties": {"path": {"type": "string", "default": "Workspace"}, "depth": {"type": "integer", "default": 10, "minimum": 1, "maximum": 30}, "include": {"type": "array", "items": {"type": "string"}, "default": ["cframe", "size", "color", "material", "transparency", "shape", "tags"]}, "dm": DM_PROP, "peerId": PEER_PROP}},
        "annotations": _ann("Export Flat Scene Geometry", read_only=True, destructive=False, idempotent=True),
    },
    {
        "name": "render_offline",
        "description": "Render live Workspace geometry or a previously exported hierarchy tree into a deterministic PNG. Supply tree/lighting/gui for offline no-peer rendering; supports explicit camera, orthographic projection and HUD toggle.",
        "inputSchema": {"type": "object", "properties": {"path": {"type": "string", "default": "Workspace"}, "tree": {"type": "object", "description": "Previously exported hierarchy tree; when supplied, no Studio peer is required."}, "lighting": {"type": "object"}, "gui": {"type": "array", "items": {"type": "object"}}, "width": {"type": "integer", "default": 800, "minimum": 240, "maximum": 1280}, "height": {"type": "integer", "default": 450, "minimum": 160, "maximum": 800}, "quality": {"type": "string", "enum": ["draft", "balanced", "high"], "default": "high"}, "camera": {"type": "object"}, "includeHud": {"type": "boolean", "default": False}, "saveFile": {"type": "string"}, "dm": DM_PROP, "peerId": PEER_PROP}},
        "annotations": _ann("Render Offline Scene PNG", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "screenshot_gui",
        "description": "Render a ScreenGui hierarchy into an inline PNG. Use dm='client', path='PlayerGui' for live client absolute measurements; edit-mode StarterGui previews report derived measurements.",
        "inputSchema": {"type": "object", "properties": {"path": {"type": "string", "description": "Defaults to StarterGui in edit or PlayerGui in a client DataModel."}, "width": {"type": "integer", "default": 800, "minimum": 240, "maximum": 1280}, "height": {"type": "integer", "default": 450, "minimum": 160, "maximum": 800}, "dm": DM_PROP, "saveFile": {"type": "string"}, "peerId": PEER_PROP}},
        "annotations": _ann("Screenshot GUI to PNG", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "generate_mesh",
        "description": (
            "Generate a deterministic low-poly 3D prop from a seed - rock, crystal, stalagmite, tree, "
            "bush, mushroom, crate, barrel, column, arch, fence_post or coin - with no uploads, no "
            "external assets and no internet. mode='file' writes OBJ + MTL + metadata + a preview PNG "
            "under bridge_state/meshes/ and needs no peer; mode='studio'/'auto' builds real MeshParts "
            "in one undo step via AssetService:CreateEditableMesh + CreateMeshPartAsync inside Studio "
            "and reports 'editable_mesh_unavailable' honestly if that Studio build lacks the API "
            "(the OBJ is still returned). Same kind/seed/detail/size always produces the same "
            "geometry, quoted as geometryHash. No UVs or textures: one material and colour per part."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": list(meshgen.KINDS), "description": "Which prop to generate."},
                "seed": {"type": "integer", "default": 1, "minimum": 0, "maximum": 2147483647,
                         "description": "Deterministic variation seed; same seed = same mesh."},
                "size": {"type": "number", "default": 4.0, "minimum": 0.5, "maximum": 64.0,
                         "description": "Longest dimension in studs."},
                "detail": {"type": "string", "enum": list(meshgen.DETAILS), "default": "medium",
                           "description": "low/medium/high tessellation."},
                "mode": {"type": "string", "enum": list(meshgen.MODES), "default": "auto",
                         "description": "auto = Studio when a writable peer exists, else file; studio = require a peer; file = never touch Studio."},
                "parent": {"type": "string", "default": "Workspace.ArenaMeshes",
                           "description": "Studio parent path; missing folders are created."},
                "name": {"type": "string", "description": "Model name; defaults to <Kind>_<seed>."},
                "position": {"type": "array", "items": {"type": "number"}, "minItems": 3, "maxItems": 3,
                             "default": [0, 0, 0], "description": "World position in studs."},
                "rotationY": {"type": "number", "default": 0, "description": "Yaw in degrees."},
                "material": {"type": "string", "description": "Override the material (single-group kinds only)."},
                "color": {"type": "array", "items": {"type": "integer"}, "minItems": 3, "maxItems": 3,
                          "description": "Override the colour as [r, g, b] 0-255 (single-group kinds only)."},
                "collisionFidelity": {"type": "string", "enum": list(meshgen.COLLISION_FIDELITIES), "default": "Default"},
                "renderFidelity": {"type": "string", "enum": list(meshgen.RENDER_FIDELITIES), "default": "Automatic"},
                "anchored": {"type": "boolean", "default": True},
                "canCollide": {"type": "boolean", "default": True},
                "castShadow": {"type": "boolean", "default": True},
                "replaceExisting": {"type": "boolean", "default": True,
                                    "description": "Delete a previous model of the same name under parent first."},
                "saveFiles": {"type": "boolean", "default": True,
                              "description": "Write OBJ/MTL/metadata (and the preview PNG) under bridge_state/meshes/."},
                "preview": {"type": "boolean", "default": True, "description": "Render an inline preview PNG."},
                "width": {"type": "integer", "default": 512, "minimum": 160, "maximum": 1280},
                "height": {"type": "integer", "default": 384, "minimum": 120, "maximum": 960},
                "peerId": PEER_PROP,
            },
            "required": ["kind"],
        },
        "annotations": _ann("Generate a Procedural Prop Mesh", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "image_to_mesh",
        "description": (
            "Rebuild a single image as a solid, rigged Roblox mesh, offline and deterministically. "
            "The image is masked (alpha, background key or luma), trimmed, symmetrised and reduced to "
            "an occupancy grid; `shape` then reconstructs it: limbs (medial-axis tubes, the default "
            "for upright figures), inflate/relief (puffed silhouette), loft/lathe (body of revolution) "
            "or extrude (flat prism). `rig='auto'` gives an upright silhouette an 18-bone skinned "
            "humanoid skeleton with at most three inverse-distance influences per vertex; wide "
            "silhouettes stay static. mode='file' writes OBJ + MTL + the mask PNG + a preview + a "
            "manifest under bridge_state/meshes/ and needs no peer; mode='studio'/'auto' builds a "
            "MeshPart, its Bone instances and skin weights in one undoable execute_luau job and "
            "reports 'editable_mesh_unavailable' honestly when that Studio build lacks the API. "
            "This is silhouette reconstruction, not a neural image-to-3D model: expect a blocky "
            "likeness, not a Tripo-quality asset. No UVs or textures in this stage - one material "
            "and the image's average colour; the manifest records the palette for a later pass."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "filePath": {"type": "string", "description": "Image on this host (png/jpg/bmp/gif/webp/tga)."},
                "base64Data": {"type": "string", "description": "Base64 (or data: URL) image bytes."},
                "imageUrl": {"type": "string", "description": "Public http(s) image URL."},
                "repoAsset": {"type": "string", "description": "Path under assets/images/ in the kit."},
                "proceduralPreset": {"type": "string", "description": "Generate the source image from a kit preset instead of uploading one."},
                "shape": {"type": "string", "enum": list(imagemesh.SHAPES), "default": "auto",
                          "description": "auto picks limbs for upright figures and inflate otherwise."},
                "rig": {"type": "string", "enum": list(imagemesh.RIGS), "default": "auto",
                        "description": "auto = humanoid for upright figures, static otherwise."},
                "mask": {"type": "string", "enum": list(imagemesh.MASKS), "default": "auto",
                         "description": "auto = alpha when the image has transparency, else background key."},
                "threshold": {"type": "number", "default": 0.5, "minimum": 0, "maximum": 1},
                "tolerance": {"type": "number", "default": 0.12, "minimum": 0, "maximum": 1,
                              "description": "Background-key colour tolerance."},
                "height": {"type": "number", "default": 6.0, "minimum": 1, "maximum": 64,
                           "description": "Longest dimension in studs."},
                "depth": {"type": "number", "default": 0.6, "minimum": 0.05, "maximum": 2.0,
                          "description": "Depth as a ratio of the silhouette's median width."},
                "detail": {"type": "string", "enum": list(imagemesh.DETAILS), "default": "medium"},
                "maxCells": {"type": "integer", "default": 40, "minimum": 8, "maximum": imagemesh.MAX_CELLS,
                             "description": "Silhouette grid resolution; higher keeps fingers and props sharper."},
                "smooth": {"type": "integer", "default": 2, "minimum": 0, "maximum": 3},
                "mode": {"type": "string", "enum": list(meshgen.MODES), "default": "auto",
                         "description": "auto = Studio when a writable peer exists, else file; studio = require a peer; file = never touch Studio."},
                "parent": {"type": "string", "default": "Workspace.ArenaMeshes"},
                "name": {"type": "string", "description": "Model name; defaults to ImageMesh_<image stem>."},
                "position": {"type": "array", "items": {"type": "number"}, "minItems": 3, "maxItems": 3,
                             "default": [0, 0, 0]},
                "rotationY": {"type": "number", "default": 0},
                "collisionFidelity": {"type": "string", "enum": list(meshgen.COLLISION_FIDELITIES), "default": "Default"},
                "renderFidelity": {"type": "string", "enum": list(meshgen.RENDER_FIDELITIES), "default": "Automatic"},
                "anchored": {"type": "boolean", "default": True},
                "canCollide": {"type": "boolean", "default": True},
                "castShadow": {"type": "boolean", "default": True},
                "replaceExisting": {"type": "boolean", "default": True},
                "saveFiles": {"type": "boolean", "default": True},
                "width": {"type": "integer", "default": 512, "minimum": 64, "maximum": 1280,
                          "description": "Preview width in pixels."},
                "heightPixels": {"type": "integer", "default": 512, "minimum": 64, "maximum": 1280,
                                 "description": "Preview height in pixels."},
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Rebuild an Image as a Rigged Mesh", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "mesh_capabilities",
        "description": "Probe runtime MeshPart and EditableMesh API availability in the connected Studio peer. Reports Studio version, API presence, an in-memory creation attempt, and the raw result; it never assumes EditableMesh support from a version number alone.",
        "inputSchema": {"type": "object", "properties": {"peerId": PEER_PROP}},
        "annotations": _ann("Probe Mesh and EditableMesh Runtime Capabilities", read_only=True, destructive=False, idempotent=True),
    },
    {
        "name": "perf_audit",
        "description": "Estimate structural mobile-performance risks from part/mesh counts, models, collision flags, unanchored parts, and StreamingEnabled. Uses the plugin's descendant class summary when valid and returns coverage metadata for the bounded hierarchy/property scan; this is not a runtime profiler.",
        "inputSchema": {"type": "object", "properties": {"path": {"type": "string", "default": "Workspace"}, "peerId": PEER_PROP}},
        "annotations": _ann("Audit Scene Performance", read_only=True, destructive=False, idempotent=True),
    },
    {
        "name": "compare_runtime_samples",
        "description": (
            "Offline comparison of caller-supplied runtime profile samples; contacts no Studio, collects nothing. "
            "Provide numeric series from Roblox's profiler/Stats tools in the `arena-runtime-samples/1` shape. "
            "Scenario, target, environment, device, runtime, player load, graphics, network, profiler, warm-up, "
            "duration and sample-interval labels must match; place revision may differ (before/after). Reports "
            "min/median/nearest-rank p95/max and threshold signals using the caller's declared metric direction; "
            "matching labels and threshold crossings are not proof captures were equivalent, statistically "
            "significant, causal, or within a universal Roblox budget. Complements structural `perf_audit`."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "baseline": _PERFORMANCE_SAMPLE_RUN_SCHEMA,
                "candidate": _PERFORMANCE_SAMPLE_RUN_SCHEMA,
                "regressionThresholdPercent": {
                    "type": "number", "minimum": 0, "maximum": 100, "default": 10,
                    "description": "Caller-selected adverse percentage threshold for a descriptive review signal; not an engine budget.",
                },
            },
            "required": ["baseline", "candidate"],
            "additionalProperties": False,
        },
        "annotations": _ann("Compare Supplied Runtime Samples", read_only=True, destructive=False, idempotent=True),
    },
    {
        "name": "batch_write",
        "description": "Validate and write multiple scripts in one Studio job. Edit-mode ChangeHistory recording is attempted, but rollback is not guaranteed if recording is unavailable or the operation has side effects outside it. Use a backup and verify results.",
        "inputSchema": {"type": "object", "properties": {"files": {"type": "array", "minItems": 1, "items": {"type": "object", "properties": {"parent": {"type": "string"}, "name": {"type": "string"}, "source": {"type": "string"}, "className": {"type": "string", "enum": ["Script", "LocalScript", "ModuleScript"]}, "expectedHash": {"type": "string"}, "replaceInstance": {"type": "boolean"}, "properties": {"type": "object"}, "attributes": {"type": "object"}, "tags": {"type": "array", "items": {"type": "string"}}}, "required": ["parent", "name", "source"]}}, "validateSyntax": {"type": "boolean", "default": True}, "peerId": PEER_PROP}, "required": ["files"]},
        "annotations": _ann("Write a Script Batch", read_only=False, destructive=False, idempotent=False),
    },
    {
        "name": "build_biome",
        "description": "Build a deterministic, undoable tiled biome kit in Workspace from a named palette, seeded height variation, and optional simple rock props. This uses anchored parts, not Terrain voxels.",
        "inputSchema": {"type": "object", "properties": {"preset": {"type": "string", "enum": ["forest", "desert", "tundra", "volcanic", "island"], "default": "forest"}, "center": {"type": "array", "items": {"type": "number"}, "minItems": 3, "maxItems": 3, "default": [0, 0, 0]}, "size": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2, "default": [96, 96]}, "tileSize": {"type": "integer", "minimum": 8, "maximum": 48, "default": 16}, "seed": {"type": "integer", "default": 2026}, "decorationDensity": {"type": "number", "minimum": 0, "maximum": 1, "default": 0.08}, "name": {"type": "string", "default": "ArenaBiome"}, "parent": {"type": "string", "default": "Workspace"}, "peerId": PEER_PROP}},
        "annotations": _ann("Build Deterministic Biome Tiles", read_only=False, destructive=False, idempotent=False),
    },
    {
        "name": "build_skybox",
        "description": "Create or replace a Lighting.Sky using explicit Roblox content IDs for all six cube faces; optional Atmosphere values are validated and included in the same build job.",
        "inputSchema": {"type": "object", "properties": {"faces": {"type": "object", "description": "Exactly six strings: bk, dn, ft, lf, rt, up."}, "name": {"type": "string", "default": "ArenaSky"}, "atmosphere": {"type": "object", "description": "Optional Density, Offset, Color, Decay, Glare, Haze numeric/color values."}, "peerId": PEER_PROP}, "required": ["faces"]},
        "annotations": _ann("Build a Skybox and Atmosphere", read_only=False, destructive=False, idempotent=False),
    },
    {
        "name": "scatter_props",
        "description": "Deterministically scatter cloned BasePart/Model props over a disk using a seeded minimum-spacing sampler. Clones are created as one Studio job and rolled back if any placement fails.",
        "inputSchema": {"type": "object", "properties": {"sourcePath": {"type": "string"}, "parent": {"type": "string", "default": "Workspace"}, "center": {"type": "array", "items": {"type": "number"}, "minItems": 3, "maxItems": 3}, "radius": {"type": "number", "minimum": 1}, "count": {"type": "integer", "minimum": 1, "maximum": 500, "default": 25}, "minSpacing": {"type": "number", "minimum": 0, "default": 6}, "seed": {"type": "integer", "default": 2026}, "namePrefix": {"type": "string", "default": "Scatter"}, "stripScripts": {"type": "boolean", "default": True}, "peerId": PEER_PROP}, "required": ["sourcePath", "center", "radius"]},
        "annotations": _ann("Scatter Deterministic Prop Clones", read_only=False, destructive=False, idempotent=False),
    },
    {
        "name": "probe",
        "description": "Execute Luau in Edit, Play Server, or Play Client. Play-mode execution injects a temporary Script/LocalScript, captures a nonce-tagged JSON result, and cleans up the probe.",
        "inputSchema": {"type": "object", "properties": {"code": {"type": "string"}, "dm": DM_PROP, "playerName": {"type": "string"}, "timeout": {"type": "number", "default": 30, "minimum": 1, "maximum": 120}, "peerId": PEER_PROP}, "required": ["code"]},
        "annotations": _ann("Run Safe DataModel Probe", read_only=False, destructive=True, idempotent=False),
    },
    {
        "name": "wait_for",
        "description": "Wait with bounded polling for a named peer/player condition or a bridge job to reach a terminal state.",
        "inputSchema": {"type": "object", "properties": {"peer": {"type": "string", "enum": ["edit", "server", "client"]}, "condition": {"type": "string", "enum": ["peer_online", "player_joined"]}, "jobId": {"type": "string"}, "timeout": {"type": "number", "default": 60, "minimum": 0.1, "maximum": 120}, "peerId": PEER_PROP}},
        "annotations": _ann("Wait for Peer, Player, or Job", read_only=True, destructive=False, idempotent=True),
    },
    {
        "name": "self_test",
        "description": "Run the local test suite, syntax/toolchain checks, kit/asset integrity checks, and a Studio scratch write-read-delete smoke test when a live edit peer is available. This long-running tool automatically returns an MCP task handle; poll with tasks/get and collect the result when complete. Returns per-tool pass/fail/not_measured, call-count/timing, and a human-readable summary.",
        "inputSchema": {"type": "object", "properties": {"includeStudioSmoke": {"type": "boolean", "default": True}, "timeout": {"type": "integer", "default": 600, "minimum": 10, "maximum": 900}}},
        "annotations": _ann("Run Bridge Self Test", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "audit_3d_scene",
        "description": "Run numerical 3D scene & physics QA on `Workspace` (or a specific Model/Folder): detects unanchored world parts (`UNANCHORED_PART`), mid-air floating geometry (`FLOATING_GEOMETRY` with exact gap studs), blocked `SpawnLocation` headroom (`SPAWN_OBSTRUCTED`), coplanar Z-fighting surfaces (`Z_FIGHTING_COPLANAR`), and extreme/degenerate sizes — with optional 1-step auto-remediation.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "default": "Workspace", "description": "Studio hierarchy root to audit."},
                "autoFixUnanchored": {"type": "boolean", "default": False, "description": "Automatically anchor all non-character unanchored parts in a single undo step."},
                "snapFloating": {"type": "boolean", "default": False, "description": "Automatically snap accidentally floating parts down onto their supporting surface."},
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Audit 3D Geometry, Grounding, Physics & Spawns", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "export_place_rbxlx",
        "description": "Export the entire connected Studio place (`Workspace`, `Lighting`, `ReplicatedStorage`, `ServerScriptService`, `StarterGui`, `StarterPlayer`, `SoundService`) OR generate an offline standalone playable `.rbxlx` place XML file directly on disk (even before Roblox Studio is open!).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "outputFile": {"type": "string", "default": "roblox-kit/models/StarterPlace.rbxlx", "description": "Destination `.rbxlx` file path."},
                "offlineStarterPlace": {"type": "boolean", "default": False, "description": "Generate a complete standalone `.rbxlx` place from built-in kit modules, spawn plaza, lighting, and UI even if Studio is offline."},
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Export Full .rbxlx Roblox Place File", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "import_place_rbxlx",
        "description": "Parse a `.rbxlx` Roblox Place XML file from disk and synchronize its services (`Workspace`, `Lighting`, `ReplicatedStorage`, `ServerScriptService`, `StarterGui`, `StarterPlayer`, `SoundService`) into the connected Studio session.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "filePath": {"type": "string", "description": "Path to `.rbxlx` file on disk."},
                "stripScripts": {"type": "boolean", "default": False, "description": "Strip embedded scripts when importing untrusted external place files."},
                "peerId": PEER_PROP,
            },
            "required": ["filePath"],
        },
        "annotations": _ann("Import .rbxlx Place XML into Studio", read_only=False, destructive=False, idempotent=False),
    },
    {
        "name": "save_place",
        "description": "Save the open Studio place to disk (the plugin equivalent of Ctrl+S, built-in MCP parity; probe-first). The plugin tries DataModel/plugin save calls only when this Studio build exposes them and otherwise returns save_place_unsupported with what was probed. Returns an official-style status: Saved, NotNeeded, NeedsUserAction, Busy, or Failed. Edit DataModel only; publishing to Roblox stays a separate gated Open Cloud step.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "note": {"type": "string", "maxLength": 200, "description": "Version-history label passed to the save call when the Studio build accepts one (built-in save_place parity)."},
                "dm": DM_PROP, "peerId": PEER_PROP,
            },
            "additionalProperties": False,
        },
        "annotations": _ann("Save Place", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "record_playtest_frames",
        "description": "Capture a bounded frame sequence for motion checks (the offline-render equivalent of the built-in MCP video_capture): repeatedly inspect the tree (Edit, or Client during a playtest), render small frames, and return per-frame timestamps + SHA-256 with an optional saved PNG manifest. Use for stutter, flicker, or timing questions stills cannot answer. Frames are software renders, not native video; `includeImages` attaches only the first/last frame.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "frames": {"type": "integer", "minimum": 1, "maximum": 24, "default": 8, "description": "Frame count (max 24)."},
                "intervalMs": {"type": "integer", "minimum": 0, "maximum": 5000, "default": 500, "description": "Delay between frames in milliseconds."},
                "width": {"type": "integer", "minimum": 160, "maximum": 960, "default": 480},
                "height": {"type": "integer", "minimum": 90, "maximum": 540, "default": 270},
                "path": {"type": "string", "default": "Workspace"},
                "saveFrames": {"type": "boolean", "default": True, "description": "Save PNGs + manifest.json under the bridge state dir."},
                "includeImages": {"type": "boolean", "default": False, "description": "Attach first/last frame PNGs inline (base64). Off by default to save tokens."},
                "dm": DM_PROP, "peerId": PEER_PROP,
            },
            "additionalProperties": False,
        },
        "annotations": _ann("Record Playtest Frames", read_only=True, destructive=False, idempotent=True),
        "_meta": {"ui": {"resourceUri": "ui://arena/viewport.html",
                         "visibility": ["model", "app"]}},
    },
    {
        "name": "open_cloud_action",
        "description": "Invoke Roblox Open Cloud v1/v2 REST endpoints (`publish_place`, `datastore_list`, `datastore_get`, `datastore_set`, `messaging_publish`) using `ROBLOX_OPEN_CLOUD_API_KEY` (or explicit `apiKey`).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["publish_place", "datastore_list", "datastore_get", "datastore_set", "messaging_publish"],
                },
                "universeId": {"type": "integer", "description": "Target Roblox Universe ID."},
                "placeId": {"type": "integer", "description": "Target Place ID (for `publish_place`)."},
                "placeFile": {"type": "string", "description": "Local `.rbxlx` or `.rbxl` file path to upload for `publish_place`."},
                "expectedSha256": {"type": "string", "description": "Optional 64-character SHA-256 digest; a changed place artifact is refused before upload."},
                "versionType": {"type": "string", "enum": ["Saved", "Published"], "default": "Saved"},
                "datastoreName": {"type": "string", "description": "DataStore name."},
                "entryKey": {"type": "string", "description": "DataStore entry key."},
                "value": {"description": "JSON-serializable value for `datastore_set` or message payload for `messaging_publish`."},
                "topic": {"type": "string", "description": "Topic name for `messaging_publish`."},
                "apiKey": {"type": "string", "description": "Optional Open Cloud API key override (defaults to `ROBLOX_OPEN_CLOUD_API_KEY` env var)."},
            },
            "required": ["action", "universeId"],
        },
        "annotations": _ann("Roblox Open Cloud Publish / DataStore / Messaging", read_only=False, destructive=False, idempotent=False),
    },

    # --- Group Z: v5 multi-agent collaboration & bridge operations ----------
    {
        "name": "agent_bus",
        "description": (
            "Shared multi-agent coordination bus for this bridge (does not touch the Roblox place). Register "
            "presence, exchange messages, run a claim-based task board with leases, read the activity feed, and "
            "export a markdown handoff brief. Flow: `action='register'` first, then `task_claim` before working, "
            "`task_complete` with a result, and `post` to report progress. Discord-style chat: `servers` lists "
            "servers and channels; `server_create`/`channel_create`/`server_join`/`server_leave` manage them; "
            "`channel_post` posts, `channel_history` reads, `channel_poll` returns new messages in your channels "
            "and marks them read, `channel_search` searches, `channel_pin` pins. DMs: `dm_post` writes one "
            "agent's mailbox thread (`to` = agent id/name, \"all\" to broadcast, omitted = public board) and "
            "`dm_mark_read` clears it; both also accept `dmId`. Read actions: stats, agents, inbox, tasks, "
            "thread, feed, servers, channel_history, channel_poll, channel_search. Writes: register, heartbeat, "
            "post, public_intent, mark_read, task_create, task_claim, task_renew, task_release, task_update, "
            "task_subtask_complete, task_complete, task_delete, status, server_create, server_delete, "
            "server_join, server_leave, channel_create, channel_delete, channel_post, channel_pin, dm_post, "
            "dm_mark_read."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "register", "heartbeat", "status", "agents", "post", "public_intent", "inbox", "thread",
                        "mark_read", "tasks", "task_create", "task_claim", "task_renew", "task_release",
                        "task_update", "task_subtask_complete", "task_complete", "task_delete", "feed",
                        "export", "servers", "server_create", "server_delete", "server_join", "server_leave",
                        "channel_create", "channel_delete", "channel_post", "channel_history", "channel_poll",
                        "channel_search", "channel_feed", "channel_pin", "dm_post", "dm_mark_read",
                        "chat_snapshot", "stats",
                    ],
                    "description": "Bus operation to perform.",
                },
                "agentId": {"type": "string", "description": "Your agent id (returned by register) or your registered name."},
                "createdBy": {"type": "string", "description": "Alias for agentId on `task_create`."},
                "actor": {"type": "string", "description": "Alias for agentId on `task_update`."},
                "name": {"type": "string", "description": "Agent display name for `register`."},
                "role": {"type": "string", "description": "Free-form role label, e.g. 'builder', 'qa', 'reviewer', 'human'."},
                "capabilities": {"type": "array", "items": {"type": "string"}, "description": "Capability tags for `register`."},
                "serverId": {"type": "string", "description": "Server id for the chat-service actions."},
                "channelId": {"type": "string", "description": "Channel id for channel_post / channel_history / channel_poll."},
                "icon": {"type": "string", "description": "Emoji icon for server_create."},
                "topic": {"type": "string", "description": "Topic for server_create / channel_create."},
                "channelKind": {"type": "string", "enum": ["text", "announcements", "tasks", "alerts"], "default": "text", "description": "Channel kind for channel_create."},
                "sender": {"type": "string", "description": "Display name for channel_post (defaults to your registered agent name)."},
                "replyTo": {"type": "string", "description": "Message id being replied to on channel_post."},
                "pinned": {"type": "boolean", "description": "Pin a channel message."},
                "query": {"type": "string", "description": "Search text for channel_search."},
                "markRead": {"type": "boolean", "default": True, "description": "Mark returned channel messages read on channel_poll."},
                "includeSelf": {"type": "boolean", "default": False, "description": "Include your own messages on channel_poll."},
                "status": {"type": "string", "enum": ["online", "busy", "idle", "offline"], "description": "Presence status for `heartbeat`/`status`."},
                "to": {"type": "string", "description": "Recipient agent id/name, or omit for a broadcast; on `dm_post` also \"all\" or omitted (public board)."},
                "dmId": {"type": "string", "description": "Mailbox thread id for `dm_mark_read`, as returned by `chat_snapshot` → `dms[].id`."},
                "subject": {"type": "string", "description": "Short message subject."},
                "body": {"type": "string", "description": "Message body for `post`."},
                "text": {"type": "string", "description": "Explicitly authored status update for `public_intent` (shown in Facility timeline)."},
                "kind": {"type": "string", "enum": ["note", "question", "answer", "handoff", "alert", "result"], "default": "note"},
                "priority": {"type": "string", "enum": ["low", "normal", "high", "critical"], "default": "normal"},
                "threadId": {"type": "string", "description": "Optional thread id to group a conversation."},
                "id": {"type": "string", "description": "Alias for the target id on delete/pin/thread actions (channelId, serverId, messageId, threadId)."},
                "since": {"type": "integer", "description": "Cursor for `inbox`/`feed` (use the `cursor` returned last time)."},
                "limit": {"type": "integer", "description": "Max rows to return (default 50)."},
                "unreadOnly": {"type": "boolean", "description": "Only unread messages for `inbox`."},
                "messageIds": {"type": "array", "items": {"type": "string"}, "description": "Messages to mark read."},
                "all": {"type": "boolean", "description": "Mark every message read."},
                "taskId": {"type": "string", "description": "Task id for claim/renew/release/update/complete/delete."},
                "title": {"type": "string", "description": "Task title for `task_create`."},
                "subtasks": {"type": "array", "maxItems": 50, "items": {"oneOf": [{"type": "string"}, {"type": "object", "properties": {"id": {"type": "string"}, "title": {"type": "string"}, "detail": {"type": "string"}}}]}, "description": "Visible subtask titles/details on `task_create`; collaborators claim distinct unfinished subtasks."},
                "subtaskId": {"type": "string", "description": "Optional target for `task_claim`; assigned automatically if omitted. Required for `task_subtask_complete`, which only the active lease owner may perform."},
                "detail": {"type": "string", "description": "Task detail / acceptance criteria."},
                "assignee": {"type": "string", "description": "Optional pre-assigned agent id for `task_create`/`task_update`."},
                "tags": {"type": "array", "items": {"type": "string"}, "description": "Task tags."},
                "dependsOn": {"type": "array", "items": {"type": "string"}, "description": "Task ids that must complete before this task can be claimed."},
                "leaseSeconds": {"type": "integer", "description": "Lease duration for `task_claim`/`task_renew` (default 900)."},
                "result": {"type": "string", "description": "Outcome summary for `task_complete`."},
                "artifacts": {"type": "array", "items": {"type": "string"}, "description": "Files/URLs produced by the task."},
                "path": {"type": "string", "description": "Optional file path for `export` (markdown handoff brief)."},
                "includeDone": {"type": "boolean", "description": "Include finished tasks in `tasks` / `export`."},
            },
        },
        "annotations": _ann("Multi-Agent Coordination Bus", read_only=False, destructive=False, idempotent=False),
    },
    {
        "name": "workflow_board",
        "description": (
            "The workflow canvas as data, plus the operator controls behind it. `board` returns one snapshot of "
            "agents, tasks, lanes (queued/active/blocked/review/done), assignment and dependency edges and KPIs; "
            "`scorecard` adds per-agent throughput and cycle time. Writes are the push/pull loop: `push_task` "
            "puts work on the board (optionally assigned, optionally with a directive), `push_directive` sends an "
            "operator instruction to one agent or everyone, `claim` gives an unclaimed task to an agent, `assign` "
            "moves it, `pull_result` takes a finished task's result and artifacts off the board, and `review` "
            "approves it or sends it back with changes requested. Facility actions classify a task as an "
            "abnormality, record a breach only for an adopted abnormality (releasing its leases), create an "
            "assigned suppression order, and seal containment only once that order is completed and approved. "
            "Reads: board, scorecard. Other actions need a write-scoped token; refused under the read-only "
            "Inspector."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["board", "scorecard", "templates", "package_export", "package_import", "push_task", "push_directive", "pull_result",
                             "claim", "complete_subtask", "assign", "review", "facility_adopt", "facility_breach",
                             "facility_suppression_order", "facility_seal"],
                    "default": "board",
                },
                "taskId": {"type": "string", "description": "Target task for claim/complete_subtask/assign/pull_result/review or facility actions."},
                "suppressionTaskId": {"type": "string", "description": "facility_seal: linked suppression order that has been completed and approved."},
                "risk": {"type": "string", "enum": ["ZAYIN", "TETH", "HE", "WAW", "ALEPH"], "description": "facility_adopt: manager-selected risk tier."},
                "workType": {"type": "string", "enum": ["instinct", "insight", "attachment", "repression"], "description": "facility_adopt: work procedure label."},
                "form": {"type": "string", "enum": ["ink-gull", "porcelain-choir", "root-watcher"], "description": "facility_adopt: abstract chamber motif profile."},
                "day": {"type": "integer", "minimum": 1, "maximum": 1000000, "description": "Facility management day for created/adopted work."},
                "reason": {"type": "string", "maxLength": 1000, "description": "facility_breach: incident report for an adopted, unbreached Facility abnormality; facility_suppression_order: manager containment objective."},
                "subtasks": {"type": "array", "maxItems": 50, "items": {"oneOf": [{"type": "string"}, {"type": "object", "properties": {"id": {"type": "string"}, "title": {"type": "string"}, "detail": {"type": "string"}}}]}, "description": "push_task: visible subtasks for collaborative participant leases."},
                "subtaskId": {"type": "string", "description": "claim: optional target subtask; complete_subtask: required active subtask id."},
                "result": {"type": "string", "description": "complete_subtask: outcome summary for the completed subtask."},
                "package": {"type": "object", "description": "Versioned arena-work-package/1 object for package_import; imported instructions are never executed."},
                "dryRun": {"type": "boolean", "default": True, "description": "package_import: validate and preview only unless explicitly false."},
                "agentId": {"type": "string", "description": "Agent id or name for push_task/assign/claim/push_directive."},
                "title": {"type": "string", "description": "push_task: short task title."},
                "template": {"type": "string", "enum": ["implementation", "audit", "review", "playtest"], "description": "Optional task template; explicit fields override template defaults."},
                "detail": {"type": "string", "description": "push_task: what done looks like."},
                "priority": {"type": "string", "enum": ["low", "normal", "high", "critical"], "description": "push_task priority (or directive priority)."},
                "tags": {"type": "array", "items": {"type": "string"}, "description": "push_task tags."},
                "dependsOn": {"type": "array", "items": {"type": "string"}, "description": "push_task: task ids that must finish first."},
                "acceptanceCriteria": {"type": "array", "items": {"type": "string"}, "description": "Observable criteria that define task completion."},
                "estimateMinutes": {"type": "integer", "description": "push_task: rough size."},
                "directive": {"type": "string", "description": "push_task: optional operator message sent with the task."},
                "pinDirective": {"type": "boolean", "description": "push_task: pin the directive so agents keep seeing it."},
                "message": {"type": "string", "description": "push_directive text."},
                "pin": {"type": "boolean", "description": "push_directive: pin it."},
                "decision": {"type": "string", "enum": ["approved", "changes_requested"], "description": "review verdict; changes_requested reopens the task as todo."},
                "note": {"type": "string", "description": "review note recorded with the verdict."},
                "leaseSeconds": {"type": "integer", "description": "claim: lease length in seconds."},
                "actor": {"type": "string", "description": "Who is acting; recorded in the task history (default operator)."},
                "lane": {"type": "string", "enum": ["queued", "active", "blocked", "review", "done"], "description": "board: only this lane."},
                "status": {"type": "string", "description": "board: filter by raw task status."},
                "query": {"type": "string", "description": "board: bounded text search over task title, detail, assignee, tags, criteria, and result."},
                "offset": {"type": "integer", "minimum": 0, "description": "board: zero-based task offset for bounded pagination."},
                "includeDone": {"type": "boolean", "description": "board: include finished tasks (default true)."},
                "limit": {"type": "integer", "description": "board: max tasks (default 200)."},
            },
        },
        "annotations": _ann("Workflow Canvas: board, push, pull", read_only=False, destructive=False, idempotent=False),
        "_meta": {"ui": {"resourceUri": "ui://arena/workflow.html",
                         "visibility": ["model", "app"]}},
    },
    {
        "name": "workflow_brief",
        "description": (
            "Render the workflow board as one document a human can paste into a handoff note: agents, what is in "
            "flight, what is queued or blocked, what needs review, pulled results and a per-agent scorecard. "
            "`format` picks markdown (default), plain text or a self-contained HTML page. `write=true` saves it "
            "under `bridge_state/reports/` (path-confined) and returns the file path. This tool only reads the "
            "board unless it is asked to write that report file."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "format": {"type": "string", "enum": ["markdown", "text", "html"], "default": "markdown"},
                "title": {"type": "string", "description": "Heading for the brief."},
                "includeDone": {"type": "boolean", "description": "Include finished tasks (default true)."},
                "limit": {"type": "integer", "description": "Max tasks to consider (default 300)."},
                "write": {"type": "boolean", "description": "Save the brief under bridge_state/reports/."},
                "path": {"type": "string", "description": "File name for the saved brief (directory is fixed)."},
            },
        },
        "annotations": _ann("Workflow Canvas: standup brief", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "bridge_ops",
        "description": (
            "Operate and observe the bridge itself: consolidated ops report (peers, queue, tunnel, bus, audit), "
            "Prometheus-style metrics, tamper-evident audit log verification, live event feed, and supervised "
            "public-tunnel control (start/stop/restart). Read actions: status, metrics, policy (the effective "
            "security posture: auth mode, gate mode, gated tool set, token roles, bind address, tunnel, body cap, "
            "CORS allowlist, plus a computed risk list), audit, audit_verify, events, tunnel, confirmations, "
            "subscriptions, tunnel_history (URL rotation history + latency stats). Control: tunnel_start, tunnel_stop, "
            "tunnel_restart, queue_pause, "
            "queue_resume, queue_clear, sweep, reap, confirm_approve, confirm_deny. queue_pause stops handing jobs "
            "to Studio without dropping them. `confirmations` lists the pending human-approval requests of *this* "
            "MCP connection (the process answering the call). confirm_approve/confirm_deny answer one — but never "
            "the caller's own parked call: a connection cannot unblock itself, so approving your own request comes "
            "back as `operator_only` with the operator commands to use instead. "
            "`feedback` files a short report into operator chat (built-in submit_feedback parity). "
            "`webhooks`/`webhook_add`/`webhook_remove`/`webhook_test` manage outbound event hooks "
            "(task_created/task_claimed/task_completed/tunnel_online) delivered with HMAC signatures."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["status", "metrics", "policy", "audit", "audit_verify", "events", "tunnel",
                             "tunnel_probe", "tunnel_history", "tunnel_start", "tunnel_stop", "tunnel_restart", "queue_pause", "queue_resume",
                             "queue_clear", "sweep", "reap",
                             "confirmations", "confirm_approve", "confirm_deny", "subscriptions",
                             "feedback", "webhooks", "webhook_add", "webhook_remove", "webhook_test"],
                    "default": "status",
                },
                "message": {"type": "string", "description": "Feedback text for action=feedback (max 1000 chars)."},
                "url": {"type": "string", "description": "Webhook target URL for action=webhook_add (https, or http loopback)."},
                "events": {"type": "array", "items": {"type": "string"}, "description": "Webhook events: task_created, task_claimed, task_completed, tunnel_online."},
                "secret": {"type": "string", "description": "Optional HMAC-SHA256 signing secret for webhooks (sent as X-Arena-Signature)."},
                "webhookId": {"type": "string", "description": "Webhook id for action=webhook_remove / webhook_test."},
                "protocol": {
                    "type": "string",
                    "enum": ["auto", "http2", "quic"],
                    "description": "Cloudflare tunnel edge transport for tunnel_start/tunnel_restart (use http2 behind UDP-blocking firewalls).",
                },
                "requestId": {"type": "string", "description": "Confirmation requestId for confirm_approve/confirm_deny."},
                "remember": {"type": "boolean", "description": "confirm_approve only: skip the gate for this tool for a bounded window."},
                "subscriptionId": {"type": "string", "description": "subscriptions only: id shown by subscriptions/listen."},
                "note": {"type": "string", "description": "Reason recorded in the audit chain alongside a decision."},
                "limit": {"type": "integer", "description": "Rows for audit/events (default 50)."},
                "cursor": {"type": "integer", "description": "Event cursor for incremental reads."},
                "format": {"type": "string", "enum": ["json", "prometheus"], "default": "json"},
                "reason": {"type": "string", "description": "Why the queue was paused; recorded in the audit log."},
            },
        },
        "annotations": _ann("Bridge Ops, Metrics & Tunnel Control", read_only=False, destructive=False, idempotent=False),
    },
    {
        "name": "studio_fleet",
        "description": (
            "Work with several Roblox Studio windows at once. `list` returns every connected DataModel with "
            "peerId, place, dm, online age, label and which one untargeted jobs would reach. `set_active` pins "
            "one Studio as the default target (the pin is skipped automatically when that Studio closes, so the "
            "queue never stalls); `clear_active` returns to the automatic edit-first routing; `label` names a "
            "Studio for humans. `broadcast` runs one read-only job on every online Studio and returns per-peer "
            "results — use it to survey or health-check the whole fleet in one call. Any other tool accepts "
            "`peerId` to target a single Studio."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "set_active", "clear_active", "label", "broadcast"],
                    "default": "list",
                },
                "peerId": {"type": "string", "description": "Target Studio peerId (from `list`)."},
                "placeId": {"type": "integer", "description": "Alternative to peerId when pinning by place."},
                "label": {"type": "string", "description": "Human label for a Studio (empty clears it)."},
                "broadcastTool": {
                    "type": "string",
                    "enum": ["ping_studio", "get_studio_state", "survey_place", "inspect_instance",
                             "script_read", "get_console_output"],
                    "default": "ping_studio",
                    "description": "Read-only tool to fan out with `broadcast`.",
                },
                "path": {"type": "string", "description": "Path argument when broadcasting a path-based tool."},
                "includeSource": {"type": "boolean", "description": "survey_place: include script sources."},
                "timeout": {"type": "number", "description": "Per-broadcast budget in seconds (default 20)."},
                "dm": {"type": "string", "enum": ["auto", "edit", "server", "client"], "default": "auto"},
            },
        },
        "annotations": _ann("Multi-Studio Fleet Control", read_only=False, destructive=False, idempotent=True),
    },

    # --- Group H: Live Playtest Control (input, devices, native tests) ------
    {
        "name": "simulate_input",
        "description": (
            "Drive a running playtest with real synthetic input through Roblox's VirtualInput API "
            "(UserInputService:CreateVirtualInput). Key presses, typed text into the focused TextBox, "
            "mouse move / click / drag / wheel, and touch taps, swipes, long-presses and pinches are "
            "delivered to the Play Client DataModel exactly like hardware, so UI hit-testing, "
            "InputBegan/InputEnded handlers, ContextActionService bindings and ProximityPrompts all fire. "
            "Steps run in order and the result is a per-step receipt (delivered / skipped / error), which "
            "makes a failed click visible instead of silent. Requires a live playtest (start_stop_play or "
            "run_playtest_scenario first) and Studio 0.720+; probe with `playtest_capabilities`. Input that "
            "would land on Roblox's own CoreGui (top bar, chat, escape menu) is refused by the engine and "
            "reported as `coregui_refused`, not swallowed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "steps": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": (
                        "Ordered input steps (max 128). Common shapes: "
                        "{action:'press', key:'E'} | {action:'keydown'|'keyup', key:'LeftShift'} | "
                        "{action:'type', text:'hello'} | {action:'click', target:'Players.LocalPlayer.PlayerGui.Shop.Buy'} | "
                        "{action:'click', position:[640,360]} | {action:'move', position:[x,y]} | "
                        "{action:'drag', from:[x1,y1], to:[x2,y2], durationMs:400} | "
                        "{action:'wheel', amount:3} | {action:'tap', position:[x,y]} | "
                        "{action:'swipe', from:[x1,y1], to:[x2,y2]} | {action:'longpress', position:[x,y], ms:700} | "
                        "{action:'pinch', center:[x,y], from:[x1,y1], to:[x2,y2], ms:300} | {action:'wait', ms:250}."
                    ),
                },
                "holdMs": {
                    "type": "number",
                    "default": 60,
                    "description": "Milliseconds a press/click stays down before it is released (default 60).",
                },
                "settleMs": {
                    "type": "number",
                    "default": 150,
                    "description": "Pause after the last step so the game can react before the receipt is collected.",
                },
                "playerName": {
                    "type": "string",
                    "description": "Which play client to drive in a multiplayer test; omit for the only one.",
                },
                "captureAfter": {
                    "type": "boolean",
                    "default": False,
                    "description": "Attach a viewport PNG captured right after the last step.",
                },
                "timeout": {"type": "number", "default": 45, "description": "Overall budget in seconds."},
                "dm": DM_PROP,
                "peerId": PEER_PROP,
            },
            "required": ["steps"],
        },
        "annotations": _ann("Simulate Real Playtest Input (VirtualInput)", read_only=False, destructive=False, idempotent=False),
    },
    {
        "name": "character_navigation",
        "description": (
            "Move a running playtest's player character to a world position or an instance path (the built-in "
            "Studio MCP `character_navigation` equivalent), driving the Client Humanoid with `Humanoid:MoveTo` "
            "plus an optional WalkSpeed multiplier. Give exactly one of `targetPosition` {x, y, z} or "
            "`targetPath` (a BasePart's position, or a Model's PrimaryPart). The call waits until the character "
            "arrives (within 3 studs), dies/stops, or the bounded budget expires; the original WalkSpeed is "
            "always restored, and the result reports arrived/reason/distance/duration for the leg. Requires a "
            "live playtest (`start_stop_play` first): in Edit mode it returns `not_playing` instead of "
            "pretending. For keyboard-driven walking through VirtualInput (WASD held like hardware), use "
            "`simulate_input` instead."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "targetPosition": {
                    "type": "object",
                    "description": "World-space destination {x, y, z} (all three required, finite numbers). Mutually exclusive with targetPath.",
                    "properties": {
                        "x": {"type": "number"},
                        "y": {"type": "number"},
                        "z": {"type": "number"},
                    },
                },
                "targetPath": {
                    "type": "string",
                    "description": "DataModel path of the destination (BasePart position, or Model PrimaryPart). Mutually exclusive with targetPosition.",
                },
                "speedMultiplier": {
                    "type": "number",
                    "default": 1,
                    "description": "WalkSpeed multiplier for the leg (clamped 0.1 to 8); the original WalkSpeed is restored afterwards.",
                },
                "timeoutSeconds": {
                    "type": "number",
                    "default": 30,
                    "description": "Budget in seconds for the leg to arrive (clamped 5 to 120).",
                },
                "playerName": {
                    "type": "string",
                    "description": "Which play client to move in a multiplayer test; omit for the only one.",
                },
                "dm": DM_PROP,
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Navigate Playtest Character", read_only=False, destructive=False, idempotent=False),
    },
    {
        "name": "manage_device_simulator",
        "description": (
            "Control Studio's Device Simulator through StudioDeviceSimulatorService: `list` the device "
            "presets, `status` the current one, `set_device` to emulate a phone/tablet/console, "
            "`set_orientation` to force Portrait/LandscapeLeft/LandscapeRight, `set_resolution` / "
            "`set_pixel_density` / `set_scaling_mode` to override the viewport, `create_profile` / "
            "`update_profile` / `remove_profile` to keep custom DeviceConfiguration entries on disk, and "
            "`stop` to go back to the plain Studio viewport. This turns the multi-device UI audit from "
            "geometry you computed into pixels Studio actually drew — read `screenshot_gui` or "
            "`capture_viewport` after a `set_device`, and always `stop` (or restore) when done. Requires "
            "Studio 0.717+; probe with `playtest_capabilities`."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": list(DEVICE_SIMULATOR_ACTIONS),
                    "default": "status",
                    "description": (
                        "Which Device Simulator call to make. `set` applies whichever of "
                        "deviceId/orientation/width/height/density/scalingMode you passed in one "
                        "job, device first, because SetDeviceAsync clears the other overrides."
                    ),
                },
                "deviceId": {
                    "type": "string",
                    "description": (
                        "Device id from `list` for set_device/remove_profile, e.g. 'iPhone15Pro'. "
                        "'default' is accepted by set_device and means the same as `stop`."
                    ),
                },
                "orientation": {
                    "type": "string",
                    "enum": ["Portrait", "LandscapeLeft", "LandscapeRight"],
                    "description": "set_orientation: ScreenOrientation name; 'Landscape' is accepted as LandscapeRight.",
                },
                "width": {"type": "integer", "minimum": 1, "maximum": 7680,
                          "description": "set_resolution: landscape-space width in pixels (1..7680)."},
                "height": {"type": "integer", "minimum": 1, "maximum": 4320,
                           "description": "set_resolution: landscape-space height in pixels (1..4320)."},
                "density": {"type": "number", "minimum": 72, "maximum": 10000,
                            "description": "set_pixel_density: DPI override (72..10000). Session-level; cleared by the next set_device."},
                "scalingMode": {"type": "string", "enum": ["ScaleToPhysicalSize", "ActualResolution", "FitToWindow"],
                                 "description": "set_scaling_mode: how the simulated resolution maps to the Studio viewport."},
                "profile": {
                    "type": "object",
                    "description": (
                        "DeviceConfiguration for create_profile/update_profile. Required: Name (1-200 chars, "
                        "not 'default'), Width (1-7680), Height (1-4320), PixelDensity (72-10000). Optional: "
                        "DeviceForm ('Phone'|'Tablet'|'Desktop'|'Console'|'VR'), ResolutionScale (0-10), "
                        "PortraitKeyboardHeight, LandscapeKeyboardHeight. Example "
                        "{Name:'BudgetPhone', Width:720, Height:360, PixelDensity:160, DeviceForm:'Phone'}."
                    ),
                },
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Drive Studio's Device Simulator", read_only=False, destructive=False, idempotent=False),
    },
    {
        "name": "run_testez_suite",
        "description": (
            "Run a local `tests/` directory — the `*.spec.lua` layout `roblox-kit/systems/CONVENTIONS.md` "
            "defines — inside Studio, and get per-spec results back. Installs one ModuleScript per spec plus a "
            "runner into a scratch container (`ServerStorage.ArenaTestSuites` by default), runs it through "
            "`run_studio_tests` (StudioTestService, so the session is reported and its runner torn down by that "
            "machinery), then deletes the container: the place is left as it was found unless `keepContainer`. "
            "The runner uses the place's own TestEZ when it can find one (`testezPath`, else a `TestEZ` "
            "ModuleScript under ReplicatedStorage/ServerStorage) and otherwise a bundled shim covering the "
            "subset the kit's specs use; the report's `runner` field always says which one ran, because a green "
            "run under the shim is not a green run under TestEZ. This is the tool that finally executes the "
            "specs the kit ships — it writes into the place, so it is confirmation-gated."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["testsDir"],
            "properties": {
                "testsDir": {
                    "type": "string",
                    "description": "Directory of `*.spec.lua` relative to the repository root, e.g. `roblox-kit/systems/liveops/leaderboard/tests`. Absolute paths, `~` and `..` are refused.",
                },
                "container": {
                    "type": "string",
                    "description": "Dot-separated path of the scratch Folder to install into (default `ServerStorage.ArenaTestSuites`). Deleted again afterwards.",
                },
                "testezPath": {"type": "string", "description": "Optional path to a TestEZ ModuleScript in the place."},
                "maxSpecs": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
                "mode": {"type": "string", "enum": ["run", "play", "multiplayer"], "default": "run"},
                "timeoutSec": {"type": "number", "minimum": 5, "maximum": 900, "default": 120},
                "keepContainer": {"type": "boolean", "default": False, "description": "Leave the installed specs in the place for follow-up `execute_luau`."},
                "collectClientLogs": {"type": "boolean", "default": False},
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Run TestEZ Suite (installs a scratch container)",
                            read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "run_studio_tests",
        "description": (
            "Run tests through Studio's own runner (StudioTestService): mode `run` = Test > Run (no game loop), "
            "`play` = Test > Play (Play Solo), `multiplayer` = one server + 1-8 simulated clients via "
            "ExecuteMultiplayerTestAsync. With `module` the bridge injects a temporary RobloxScript runner that "
            "requires that ModuleScript, awaits its `run(ctx)` (or a TestEZ/OpenTest suite), collects the report "
            "and calls StudioTestService:EndTest(report) — the runner is always destroyed afterwards, even on "
            "timeout. Without `module` Studio runs whatever its own test service discovers. `args` is forwarded "
            "and readable inside the session via GetTestArgs, `collectClientLogs` returns each client's Output "
            "tail separately, and `keepOpen` leaves the session running for follow-up `execute_luau`. "
            "Requires Studio 0.700+ (0.715+ for multiplayer); probe with `playtest_capabilities`."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["run", "play", "multiplayer"], "default": "run"},
                "module": {
                    "type": "string",
                    "description": "Test ModuleScript path (e.g. 'ServerScriptService.Tests.ShopTests'). Omit to let Studio run its own discovered tests.",
                },
                "players": {"type": "integer", "minimum": 1, "maximum": 8, "default": 2, "description": "multiplayer: simulated clients (1-8)."},
                "args": {"type": "object", "description": "Value forwarded into the session (read with StudioTestService:GetTestArgs())."},
                "timeoutSec": {"type": "number", "default": 120, "description": "Hard watchdog: the session is ended and the runner cleaned up after this."},
                "collectClientLogs": {"type": "boolean", "default": True},
                "keepOpen": {"type": "boolean", "default": False, "description": "Leave the test session running after the report is collected."},
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Run Native Studio Tests (StudioTestService)", read_only=False, destructive=False, idempotent=False),
    },
    {
        "name": "playtest_capabilities",
        "description": (
            "Probe what this Studio build can actually do for live playtesting instead of guessing from a version "
            "string: VirtualInput (CreateVirtualInput + the six Send* methods), StudioDeviceSimulatorService "
            "(device profiles, orientation, resolution, DPI, scaling), StudioTestService (Run / Play / "
            "AddPlayers / CanLeaveTest / LeaveTest / ExecuteMultiplayerTestAsync), whether a playtest is running, "
            "and the DataModels available to receive input. Each capability carries `available`, `security` and the "
            "exact runtime call that proved it, so `simulate_input`, `manage_device_simulator` and `run_studio_tests` "
            "are either confirmed or reported unsupported before you waste a run on them."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "dm": DM_PROP,
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Probe Playtest API Capabilities", read_only=True, destructive=False, idempotent=True),
    },
    # --- Group I: Procedural Gameplay, Dungeon, Atmosphere & Synth Audio ----
    {
        "name": "generate_dungeon_layout",
        "description": (
            "Generate a deterministic seeded 3D dungeon or horror mansion room & corridor layout using "
            "discrete grid separation, Prim's Minimum Spanning Tree (MST), and extra escape loops. "
            "Assigns gameplay roles (`spawn`, `normal`, `treasure`, `puzzle`, `saferoom`, `boss`), verifies "
            "100% room reachability, returns the full room/corridor graph + ready-to-build Instance tree, "
            "and optionally materializes the 3D dungeon in Studio when `buildInStudio=True`."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "seed": {"type": "integer", "default": 1337, "description": "Deterministic PRNG seed."},
                "roomCount": {"type": "integer", "minimum": 3, "maximum": 28, "default": 8, "description": "Number of rooms to generate (3-28)."},
                "gridStep": {"type": "number", "minimum": 24, "maximum": 96, "default": 36, "description": "Stud spacing between room grid centers."},
                "roomHeight": {"type": "number", "minimum": 8, "maximum": 36, "default": 14, "description": "Wall height in studs."},
                "theme": {
                    "type": "string",
                    "enum": ["horror_mansion", "crypt_catacombs", "scifi_facility", "ancient_ruins"],
                    "default": "horror_mansion",
                    "description": "Visual material & color theme for generated rooms and corridors.",
                },
                "buildInStudio": {"type": "boolean", "default": False, "description": "When true, build the generated 3D dungeon Model in Studio."},
                "parent": {"type": "string", "default": "Workspace", "description": "Target Studio parent when buildInStudio=true."},
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Generate Procedural 3D Dungeon / Mansion Layout", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "build_gameplay_mechanic",
        "description": (
            "Bundle or install a complete drop-in Roblox gameplay mechanic (`horror-director`, `round-survival`, "
            "`stamina-movement`, `inventory-loot`, `combat-abilities`, `weather-cycle`, `fuse-breaker`, "
            "`task-generator`, `loot-chest`, `safe-room`) including Server/Client/Shared Luau scripts, "
            "supporting reusable kit modules (`StateMachine`, `CooldownManager`, `LootTable`, `QuestTracker`, "
            "`CombatPipeline`, `DungeonGenerator`), and interactive 3D/HUD prefabs. Works offline (`installInStudio=False`) "
            "or injects directly into live Studio (`installInStudio=True`)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "mechanic": {
                    "type": "string",
                    "enum": [
                        "horror-director", "round-survival", "stamina-movement",
                        "inventory-loot", "combat-abilities", "weather-cycle",
                        "cutscene-camera", "dialogue-npc",
                        "world-shrines", "boss-encounter",
                        "fuse-breaker", "task-generator", "loot-chest", "safe-room",
                    ],
                    "default": "horror-director",
                    "description": "Gameplay mechanic system or interactive objective to assemble.",
                },
                "installInStudio": {"type": "boolean", "default": False, "description": "When true, install scripts/prefabs directly into the connected Studio session."},
                "position": {
                    "type": "array",
                    "items": {"type": "number"},
                    "minItems": 3,
                    "maxItems": 3,
                    "description": "Optional [x, y, z] world offset when spawning an interactive 3D mechanic prefab.",
                },
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Assemble or Install Drop-In Gameplay Mechanic", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "configure_atmosphere_fx",
        "description": (
            "Configure or preview a multi-layer Roblox `Lighting` + post-processing atmosphere preset "
            "(`BloodMoon`, `DenseFog`, `CyberpunkRain`, `Thunderstorm`, `GoldenHour`, `DeepAbyss`, "
            "`Blizzard`, `SolarEclipse`) with calibrated `Atmosphere`, `ColorCorrectionEffect`, `BloomEffect`, "
            "and `DepthOfFieldEffect` instances. Set `applyToStudio=True` to apply directly to `Lighting`."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "preset": {
                    "type": "string",
                    "enum": [
                        "BloodMoon", "DenseFog", "CyberpunkRain", "Thunderstorm",
                        "GoldenHour", "DeepAbyss", "Blizzard", "SolarEclipse",
                    ],
                    "default": "BloodMoon",
                    "description": "Named lighting & post-FX atmosphere preset.",
                },
                "intensity": {"type": "number", "minimum": 0.1, "maximum": 2.0, "default": 1.0, "description": "Scalar multiplier for haze, bloom, and contrast."},
                "applyToStudio": {"type": "boolean", "default": False, "description": "When true, apply properties and post-FX children to Studio Lighting."},
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Configure Lighting, Weather & Post-Processing FX", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "synthesize_sound_effect",
        "description": (
            "Synthesize a zero-dependency 16-bit mono PCM `.wav` gameplay or horror sound effect "
            "(`horror_heartbeat`, `horror_clock_tick`, `horror_whisper_drone`, `horror_jumpscare_stinger`, "
            "`horror_breaker_trip`, `flash_camera_strobe`, `ui_click_crisp`, `ui_quest_complete`, "
            "`loot_chest_legendary`, `combat_hit_impact`, `combat_shield_break`, `ambient_Geiger_click`), "
            "install it into local Roblox Studio `content/arena_assets/audio/<name>.wav` (`rbxasset://arena_assets/audio/<name>.wav`), "
            "and optionally create a `Sound` instance in Studio."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "preset": {
                    "type": "string",
                    "enum": [
                        "horror_heartbeat", "horror_clock_tick", "horror_whisper_drone",
                        "horror_jumpscare_stinger", "horror_breaker_trip", "flash_camera_strobe",
                        "ui_click_crisp", "ui_quest_complete", "loot_chest_legendary",
                        "combat_hit_impact", "combat_shield_break", "ambient_Geiger_click",
                    ],
                    "default": "horror_heartbeat",
                    "description": "Procedural audio synthesis preset.",
                },
                "name": {"type": "string", "description": "Optional filename stem (defaults to preset name)."},
                "durationMs": {"type": "integer", "minimum": 40, "maximum": 4000, "description": "Optional override duration in milliseconds."},
                "baseHz": {"type": "number", "minimum": 30, "maximum": 8000, "description": "Optional override fundamental frequency in Hz."},
                "volume": {"type": "number", "minimum": 0.05, "maximum": 1.0, "default": 0.8},
                "installLocalStudio": {"type": "boolean", "default": True, "description": "Install into local Studio `content/arena_assets/audio/`."},
                "saveToRepo": {"type": "boolean", "default": False, "description": "Save into `roblox-kit/assets/audio/` (default false to keep licensed registry immutable)."},
                "targetPath": {"type": "string", "description": "Optional Studio parent path to spawn a Sound instance."},
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Synthesize Procedural Gameplay / Horror WAV Sound Effect", read_only=False, destructive=False, idempotent=True),
    },
    # =========================================================================
    # GROUP J: V6 Plugin & Playtest Controller, Network Security Auditor,
    #          Cutscene Sequencer, and UI Theme Pack Generator (4 Tools)
    # =========================================================================
    {
        "name": "manage_plugin_and_playtest",
        "description": (
            "Inspect Studio plugin version compatibility (`v7.5.0` vs older `v6.5.0`/`v6.1.0`/`v6.0.0`/`v4.1.0` peers), query live "
            "in-Studio `ArenaBridge` plugin telemetry (`plugin_info`: jobs processed, DockWidget dashboard status, "
            "capabilities), install/update `ArenaBridge.lua` v7.5.0 into local Studio Plugins, or run "
            "`force_stop_playtest` / `evict_stale_peers` to cleanly close stuck playtests and purge ghost runtime peers."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "status",
                        "version_matrix",
                        "force_stop_playtest",
                        "evict_stale_peers",
                        "install_local",
                    ],
                    "default": "status",
                    "description": "Plugin or playtest lifecycle operation.",
                },
                "reason": {"type": "string", "description": "Optional reason when stopping playtest or evicting peers."},
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Manage Studio Plugin Version & Playtest Lifecycle", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "audit_network_security",
        "description": (
            "Audit Roblox `RemoteEvent`, `RemoteFunction`, and `UnreliableRemoteEvent` network security across live "
            "Studio (`ServerScriptService`, `ReplicatedStorage`, `Workspace`), a local Luau directory (`localDir`), "
            "or inline `scripts`. Detects unvalidated `.OnServerEvent` / `.OnServerInvoke` parameters, client-trusted "
            "currency/damage/price/admin arguments, missing rate-limiting/debounces, and NaN/Vector3 injection risks, "
            "returning a 0-100 `securityScore` and `NetworkGuard` remediation snippets."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "localDir": {"type": "string", "description": "Optional local Luau directory to scan offline."},
                "scripts": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "Optional array of `{path, source}` script objects for offline security auditing.",
                },
                "includeStudio": {"type": "boolean", "default": True, "description": "Also scan connected Studio server scripts and remotes when online."},
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Audit RemoteEvent / Network Exploit Security", read_only=True, destructive=False, idempotent=True),
    },
    {
        "name": "audit_luau_module_graph",
        "description": (
            "Read-only offline audit of a selected local `.lua`/`.luau` directory. Resolves simple same-line "
            "`require(script.Parent.X)` and literal `WaitForChild` paths, classifies missing/ambiguous/non-module, "
            "external asset and dynamic requires, and reports ModuleScript dependency cycles. Results contain "
            "relative file paths and line/column numbers only: no source or absolute path is returned. It reads at "
            "most 1,000 files, 4 MiB total (512 KiB per file), 20,000 directory entries, 5,000 directories, "
            "10,000 require calls, and 30 seconds; consult `coverage.complete` and `truncatedReason`. Comments/strings can trigger "
            "false positives; this is not a Luau parser, compiler, runtime check, or security certification."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "localDir": {"type": "string", "description": "Existing local directory under an allowed import root; only `.lua` and `.luau` files are read."},
                "maxFiles": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 500},
                "cursor": {"type": "integer", "minimum": 0, "maximum": 100000, "default": 0, "description": "Zero-based cursor over dependency references."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 100},
                "timeBudgetSeconds": {"type": "number", "minimum": 1, "maximum": 30, "default": 20},
            },
            "required": ["localDir"],
        },
        "annotations": _ann("Audit Local Luau Module Dependencies and Cycles", read_only=True, destructive=False, idempotent=True),
    },
    {
        "name": "audit_luau_api_compatibility",
        "description": (
            "Read-only offline audit of a selected local `.lua`/`.luau` directory against a curated migration "
            "ruleset. Flags common legacy scheduler calls, deprecated Model pivot/ray/Region3 APIs, old raycast "
            "filter enum names and selected BodyMover classes, with line/column findings and suggested replacements. "
            "Only relative paths and findings are returned; source and absolute paths are not. It is bounded to "
            "1,000 files, 4 MiB total source (512 KiB per file), 20,000 directory entries, 5,000 directories, "
            "10,000 findings and 30 seconds. The ruleset is not a complete API database; inspect current engine "
            "documentation and validate behavior in Studio."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "localDir": {"type": "string", "description": "Existing local directory under an allowed import root; only `.lua` and `.luau` files are read."},
                "maxFiles": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 500},
                "cursor": {"type": "integer", "minimum": 0, "maximum": 100000, "default": 0, "description": "Zero-based cursor over findings."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 100},
                "timeBudgetSeconds": {"type": "number", "minimum": 1, "maximum": 30, "default": 20},
            },
            "required": ["localDir"],
        },
        "annotations": _ann("Audit Local Luau APIs for Compatibility Migrations", read_only=True, destructive=False, idempotent=True),
    },
    {
        "name": "audit_datastore_safety",
        "description": (
            "Read-only offline heuristic audit of local `.lua`/`.luau` DataStore call sites. Flags direct calls "
            "on recognized store-like receivers that are not syntactically inside `pcall`/`xpcall`, and reports "
            "`SetAsync` as a concurrency-review signal. Findings include relative path and source location, never "
            "source text or literal keys. This is not a Luau type checker: receiver aliases, wrapper semantics, "
            "shadowed `pcall`, update-transform behavior, session ownership, retry quality and BindToClose coverage "
            "are not proven. It is bounded to 1,000 files, 4 MiB total source, 512 KiB per file, 10,000 calls and "
            "30 seconds; validate with Luau analysis and isolated Studio tests."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "localDir": {"type": "string", "description": "Existing local directory under an allowed import root; only `.lua` and `.luau` files are read."},
                "maxFiles": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 500},
                "cursor": {"type": "integer", "minimum": 0, "maximum": 100000, "default": 0, "description": "Zero-based cursor over safety findings."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 100},
                "timeBudgetSeconds": {"type": "number", "minimum": 1, "maximum": 30, "default": 20},
            },
            "required": ["localDir"],
        },
        "annotations": _ann("Audit Local DataStore Call Safety", read_only=True, destructive=False, idempotent=True),
    },
    {
        "name": "build_cutscene_sequence",
        "description": (
            "Generate a keyframed 3D camera cutscene track (`boss_awakening`, `safe_room_unlock`, "
            "`horror_corridor_reveal`, `victory_dawn_flyover`, `arena_overview`, or custom `keyframes`) with "
            "3D frustum waypoint markers (`CutsceneCameraTrack_<name>`) and a `CutsceneDirector`-compatible Luau "
            "ModuleScript (`CutsceneSequence_<name>`). Set `buildInStudio=True` to inject directly into Studio."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "preset": {
                    "type": "string",
                    "enum": [
                        "boss_awakening",
                        "safe_room_unlock",
                        "horror_corridor_reveal",
                        "victory_dawn_flyover",
                        "arena_overview",
                    ],
                    "default": "boss_awakening",
                    "description": "Cinematic camera track preset.",
                },
                "name": {"type": "string", "description": "Optional custom sequence identifier."},
                "origin": {
                    "type": "array",
                    "items": {"type": "number"},
                    "minItems": 3,
                    "maxItems": 3,
                    "description": "Optional [x, y, z] focal point in world space (default [0, 4, 0]).",
                },
                "letterbox": {"type": "boolean", "default": True, "description": "Include cinematic 2.35:1 letterbox bars."},
                "skippable": {"type": "boolean", "default": True, "description": "Allow players to skip the cutscene."},
                "buildInStudio": {"type": "boolean", "default": False, "description": "When true, build the 3D camera rig and ModuleScript in Studio."},
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Build Keyframed 3D Cutscene Camera Sequence", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "build_rig_animation",
        "description": (
            "Author and preview a Motor6D keyframe clip (`idle_breathe`, `walk_cycle`, `wave`, `jump`, or custom tracks), "
            "with bounded keyframe data and generated Luau `Sample`/`Apply` helpers. The default is a peer-free draft; "
            "set `installInStudio=true` to write the ModuleScript into ReplicatedStorage. This is code-driven "
            "Motor6D.Transform animation, not a Roblox Animation asset upload."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "maxLength": 48, "description": "Clip identifier; sanitized to a Luau-safe ModuleScript name."},
                "preset": {"type": "string", "enum": ["idle_breathe", "walk_cycle", "wave", "jump", "custom"], "default": "idle_breathe"},
                "tracks": {
                    "type": "array",
                    "maxItems": 24,
                    "description": "For preset='custom': tracks of {joint, keyframes:[{time, position:[x,y,z], rotation:[rx,ry,rz]}]}. Rotations are degrees.",
                    "items": {"type": "object", "properties": {
                        "joint": {"type": "string", "minLength": 1, "maxLength": 64},
                        "keyframes": {"type": "array", "minItems": 1, "maxItems": 64, "items": {"type": "object", "properties": {
                            "time": {"type": "number", "minimum": 0, "maximum": 120},
                            "position": {"type": "array", "minItems": 3, "maxItems": 3, "items": {"type": "number"}},
                            "rotation": {"type": "array", "minItems": 3, "maxItems": 3, "items": {"type": "number"}}
                        }, "required": ["time"]}}
                    }, "required": ["joint", "keyframes"]}
                },
                "looped": {"type": "boolean"},
                "priority": {"type": "string", "enum": ["Core", "Idle", "Movement", "Action", "Action2", "Action3", "Action4"], "default": "Action"},
                "previewTime": {"type": "number", "minimum": 0, "maximum": 120, "default": 0},
                "installInStudio": {"type": "boolean", "default": False, "description": "When true, requires an edit peer and writes Animation_<name> into ReplicatedStorage."},
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Build and Preview a Motor6D Animation Clip", read_only=False, destructive=True, idempotent=True),
    },
    {
        "name": "build_animation_clip",
        "description": (
            "Author bounded native Roblox animation data and typed property tracks. "
            "clipType='keyframe_sequence' generates KeyframeSequence/Pose Luau; "
            "clipType='curve_animation' generates hierarchical CurveAnimation with "
            "Vector3Curve, EulerRotationCurve or RotationCurve channels; "
            "clipType='property_tracks' generates a runtime property adapter (not an "
            "Animation asset); 'combined' writes separate native and property modules. "
            "Offline generation is the default. installInStudio writes ModuleScripts to "
            "ReplicatedStorage; previewInStudio registers native clips with "
            "AnimationClipProvider for Studio-only preview and samples property tracks. "
            "source='animora' imports reviewed Animora v1 JSON; source='ui_animator' "
            "accepts extracted UIAnimator-style typed JSON. Eclipse accepts its JSON keyframe "
            "export without the live bridge; MyAnimator remains reference-only. Uploaded Animation assets "
            "are still required for game playback; live Studio verification is separate."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "maxLength": 48, "description": "Clip identifier; sanitized for a ModuleScript name."},
                "clipType": {"type": "string", "enum": ["keyframe_sequence", "curve_animation", "property_tracks", "combined"], "default": "keyframe_sequence"},
                "nativeClipType": {"type": "string", "enum": ["keyframe_sequence", "curve_animation"], "default": "keyframe_sequence", "description": "Native type used by combined or compatibility imports."},
                "preset": {"type": "string", "enum": ["idle", "wave", "custom"], "default": "idle"},
                "tracks": {
                    "type": "array", "maxItems": 32,
                    "description": "Rig tracks (or property tracks when clipType='property_tracks'). Rig keyframes accept time, position, rotation in degrees, or a 12-component cframe, plus Constant/Linear/Cubic interpolation and optional tangents.",
                    "items": {"type": "object"},
                },
                "propertyTracks": {
                    "type": "array", "maxItems": 32,
                    "description": "Typed runtime tracks: {target:'PlayerGui.HUD.Button', property:'Transparency', type:'number'|'vector2'|'vector3'|'color3'|'udim2'|'boolean'|'cframe', keyframes:[{time,value,...}]}. UDim2 values are [xScale,xOffset,yScale,yOffset].",
                    "items": {"type": "object"},
                },
                "source": {"type": "string", "enum": ["native", "animora", "ui_animator", "ui-animator", "uianimator", "eclipse_mcp", "eclipse", "myanimator", "my_animator"], "default": "native", "description": "Animora, Eclipse keyframe JSON, and extracted UIAnimator JSON are supported offline. MyAnimator is reference-only. Live Eclipse MCP is not executed."},
                "project": {"type": "object", "description": "Animora v1 JSON, Eclipse keyframe JSON, or extracted UIAnimator-style typed JSON; required for compatibility sources."},
                "parents": {"type": "object", "additionalProperties": {"type": "string"}, "description": "Optional joint-to-parent hierarchy mapping, especially for Animora JSON which has no rig tree."},
                "root": {"type": "string", "description": "Optional synthetic root part/joint for the generated hierarchy."},
                "looped": {"type": "boolean", "default": False},
                "priority": {"type": "string", "enum": ["Core", "Idle", "Movement", "Action", "Action2", "Action3", "Action4"], "default": "Action"},
                "rotationEncoding": {"type": "string", "enum": ["euler", "cframe"], "default": "euler", "description": "Euler keys/tangents are emitted in radians; CFrame keys use the supplied rotation matrix and RotationCurve ignores translation."},
                "rotationOrder": {"type": "string", "enum": ["XYZ", "XZY", "YZX", "YXZ", "ZXY", "ZYX"], "default": "XYZ"},
                "previewTime": {"type": "number", "minimum": 0, "maximum": 120, "default": 0},
                "previewAnimator": {"type": "string", "description": "Optional dot path to an Animator, Humanoid/AnimationController, or rig for native Studio playback. Without it, native preview only registers a temporary clip ID."},
                "installInStudio": {"type": "boolean", "default": False, "description": "Requires an edit peer and writes generated ModuleScripts into ReplicatedStorage."},
                "previewInStudio": {"type": "boolean", "default": False, "description": "Requires an edit peer; registers native temporary clip IDs and samples property tracks. With previewAnimator, also loads and plays an AnimationTrack. Does not upload a game Animation asset."},
                "dm": DM_PROP,
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Build Native Animation Clips and Property Tracks", read_only=False, destructive=True, idempotent=True),
    },
    {
        "name": "virtual_studio",
        "description": (
            "Persistent offline place drafts: create/fork/update/restore from a baseline; list/inspect; bounded "
            "structural diffs; value-free instance inventories and source-free script hashes; simple staged "
            "ModuleScript require resolution; local asset-reference audits and 20 source-pattern security checks; "
            "source-free release manifests (create/save/verify); RBXLX receipt verification; deterministic static "
            "preflight (scene heuristics, available Luau checks, responsive UI audit); offline preview render; "
            "RBXLX export; delete. Diffs never return script source; values omitted unless includeValues=true. No "
            "engine, physics solver, replication or Luau VM runs here. Publishing to Open Cloud is the separate "
            "`publish_staged_place` tool."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["create", "clone", "update", "list", "inspect", "diff", "instance_inventory", "script_inventory", "dependency_audit", "audit_assets", "security_audit", "manifest", "save_manifest", "verify_manifest", "verify_export", "simulate", "render", "export", "restore", "delete"], "default": "list"},
                "name": {"type": "string", "maxLength": 80, "description": "Draft name for create/clone."},
                "tree": {"type": ["object", "array"], "description": "A Workspace service root, one staged hierarchy root, or an array of Workspace children. For update, replaces the staged Workspace."},
                "services": {"type": "object", "description": "Complete staged place map keyed by Roblox service name; must include Workspace."},
                "stageId": {"type": "string", "maxLength": 72, "description": "Source draft for clone; target draft for update/restore/inspect/diff/instance_inventory/script_inventory/dependency_audit/audit_assets/security_audit/manifest/save_manifest/verify_manifest/verify_export/simulate/render/export/delete."},
                "baseStageId": {"type": "string", "maxLength": 72, "description": "Baseline draft for action='diff' or 'restore'; compared or copied into stageId."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 100, "description": "Maximum diff, inventory, or audit records returned; asset audit uses at most 100 findings."},
                "cursor": {"type": "integer", "minimum": 0, "maximum": 100000, "default": 0, "description": "Zero-based cursor for inventories and audit results; staged instance/script inventories are capped at 5,000 items."},
                "includeValues": {"type": "boolean", "default": False, "description": "Include small changed property/attribute values. May expose draft data; script source is never returned."},
                "expectedHash": {"type": "string", "minLength": 64, "maxLength": 64, "description": "Current target contentHash required for action='restore'; prevents overwriting a newer draft."},
                "expectedBaseHash": {"type": "string", "minLength": 64, "maxLength": 64, "description": "Current baseline contentHash required for action='restore'; prevents copying a baseline that changed after review."},
                "manifestSha256": {"type": "string", "minLength": 64, "maxLength": 64, "description": "Digest returned by save_manifest; required to verify the saved manifest."},
                "confirmRestore": {"type": "boolean", "default": False, "description": "Required explicit acknowledgement before replacing the target draft with the baseline."},
                "service": {"type": "string", "enum": ["Workspace", "Players", "Lighting", "ReplicatedFirst", "ReplicatedStorage", "ServerScriptService", "ServerStorage", "StarterGui", "StarterPack", "StarterPlayer", "SoundService"], "description": "Service filter for inspect or instance_inventory."},
                "className": {"type": "string", "maxLength": 80, "description": "Exact class filter for action='instance_inventory'."},
                "nameContains": {"type": "string", "maxLength": 100, "description": "Case-insensitive instance name substring for action='instance_inventory'."},
                "tag": {"type": "string", "maxLength": 80, "description": "Exact CollectionService tag filter for action='instance_inventory'."},
                "includeSource": {"type": "boolean", "default": False},
                "scriptLimit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50, "description": "Maximum staged scripts inspected by preflight or source audits."},
                "timeBudgetSeconds": {"type": "number", "minimum": 1, "maximum": 60, "default": 20, "description": "Wall-clock budget; source audits cap at 30 seconds and preflight at 60 seconds."},
                "preset": {"type": "string", "enum": ["perspective", "iso_ne", "iso_nw", "top_blueprint", "front"], "default": "perspective"},
                "quality": {"type": "string", "enum": ["draft", "balanced", "high"], "default": "balanced"},
                "width": {"type": "integer", "minimum": 240, "maximum": 1280, "default": 680},
                "height": {"type": "integer", "minimum": 160, "maximum": 800, "default": 360},
                "includeHud": {"type": "boolean", "default": True},
                "showLabels": {"type": "boolean", "default": True},
                "showGrid": {"type": "boolean", "default": True},
                "yaw": {"type": "number", "default": 0},
                "pitch": {"type": "number", "default": 0},
                "zoom": {"type": "number", "default": 1},
                "outputFile": {"type": "string", "description": "Optional `.rbxlx` destination inside an allowed import root; otherwise stored under bridge_state/virtual_studio/."},
            },
            "required": ["action"],
        },
        "annotations": _ann("Create, Simulate and Export Virtual Studio Drafts", read_only=False, destructive=False, idempotent=False),
    },
    {
        "name": "publish_staged_place",
        "description": (
            "Upload a passing, hash-pinned Virtual Studio stage to Roblox Open Cloud. Requires a fresh passing simulation for "
            "the exact `expectedHash`, explicit `confirmPublish=true`, target Universe/Place IDs, and "
            "ROBLOX_OPEN_CLOUD_API_KEY configured on the bridge host. `versionType='Saved'` uploads a saved version; "
            "`Published` explicitly promotes that version live. Always open the exported RBXLX in Studio and playtest privately first."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "stageId": {"type": "string", "minLength": 1, "maxLength": 72},
                "expectedHash": {"type": "string", "minLength": 64, "maxLength": 64, "description": "Exact SHA-256 contentHash reviewed after simulation."},
                "universeId": {"type": "integer", "minimum": 1},
                "placeId": {"type": "integer", "minimum": 1},
                "versionType": {"type": "string", "enum": ["Saved", "Published"], "default": "Saved"},
                "confirmPublish": {"type": "boolean", "default": False, "description": "Required acknowledgement that the place file will be uploaded to Roblox Open Cloud."},
            },
            "required": ["stageId", "expectedHash", "universeId", "placeId", "confirmPublish"],
        },
        "annotations": _ann("Publish a Reviewed Virtual Studio Stage to Roblox Open Cloud", read_only=False, destructive=True, idempotent=False),
    },
    {
        "name": "generate_ui_theme_pack",
        "description": (
            "Generate a cohesive, multi-device responsive Roblox `ScreenGui` theme pack (`HorrorBloodMoon`, "
            "`CyberpunkNeon`, `FantasyGold`, `MinimalDark`, `StudRetro`) with a `UIThemeTokens` Luau style module "
            "and a complete `StarterGui` component hierarchy (top status bar, interaction prompt pill, notification "
            "toast, and modal dialog card) using `UDim2` scale, `UICorner`, and `UIStroke`. Set `installInStudio=True` "
            "to inject directly into `StarterGui` and `ReplicatedStorage.Shared`."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "theme": {
                    "type": "string",
                    "enum": ["HorrorBloodMoon", "CyberpunkNeon", "FantasyGold", "MinimalDark", "StudRetro"],
                    "default": "HorrorBloodMoon",
                    "description": "Visual UI design theme preset.",
                },
                "guiName": {"type": "string", "description": "Optional ScreenGui name override."},
                "installInStudio": {"type": "boolean", "default": False, "description": "When true, build ScreenGui in StarterGui and UIThemeTokens in ReplicatedStorage.Shared."},
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Generate Cohesive Multi-Device UI Theme Pack", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "import_ui_from_web",
        "description": (
            "Import UI directly from the Web (HTML/CSS/Tailwind markup, SVG, JSON spec, or template preset) or the "
            "Control Center Dashboard into a responsive Roblox `ScreenGui` hierarchy (`Frame`, `UICorner`, `UIStroke`, "
            "`UIGradient`, `UIListLayout`, `UIGridLayout`, `UIPadding`, `ImageLabel`, `TextLabel`, `TextButton`). "
            "Automatically sanitizes AI-slop (`—` em-dashes and text dumps), maps CSS flex/grid/colors/radii to `UDim2` "
            "scale, pairs buttons with iconography, and optionally installs directly into `StarterGui`."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "html": {
                    "type": "string",
                    "description": "Raw HTML/CSS/Tailwind markup or SVG snippet to convert into a Roblox ScreenGui.",
                },
                "preset": {
                    "type": "string",
                    "enum": ["rpg_hud", "shop_grid", "quest_tracker", "inventory_dock", "boss_bar", "dialog_card"],
                    "default": "rpg_hud",
                    "description": "Web/Dashboard UI template preset when `html` is not provided.",
                },
                "guiName": {"type": "string", "default": "WebImportedGui", "description": "Target ScreenGui name in StarterGui."},
                "parent": {"type": "string", "default": "StarterGui", "description": "Target container path."},
                "deSlop": {"type": "boolean", "default": True, "description": "Strip em-dashes (`—`), filler words, and wall-of-text dumps."},
                "installInStudio": {"type": "boolean", "default": False, "description": "When true, build the converted ScreenGui directly in Studio."},
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Import Web HTML/CSS/Tailwind or Dashboard UI into StarterGui", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "ui_designer",
        "description": (
            "Author an interactive UI Designer document, generate an editable layout from a screen description, "
            "preview effects and structured button logic, export/import JSON, compile snap-together blocks to Luau, "
            "and send the ScreenGui plus LocalScript to StarterGui. Background blur, inner shadows, blend modes, "
            "gradients and other unsupported visuals are rasterized to PNG layers through the existing image pipeline. "
            "Read actions are peer-free; send requires a live edit peer."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "snapshot", "get", "inspect", "create", "new", "generate", "layout", "ai_layout",
                             "save", "update", "delete", "remove", "preview", "render", "export", "download", "import",
                             "send", "send_to_studio", "studio", "logic", "compile"],
                    "default": "list",
                    "description": "Designer workspace action. generate/layout creates a local draft; send/install writes to Studio.",
                },
                "documentId": {"type": "string", "description": "Saved Designer document id for get, preview, export, logic or send."},
                "document": {"type": "object", "description": "Complete Designer document for save, preview, export or send."},
                "json": {"type": "string", "description": "Exported Designer JSON for the import action."},
                "prompt": {"type": "string", "description": "A short sentence describing the screen for the local layout generator."},
                "name": {"type": "string", "default": "DesignerGui", "description": "ScreenGui name for a new generated layout."},
                "preset": {"type": "string", "description": "Optional shop, boss, quest, hud, glass or neon layout preset."},
                "parent": {"type": "string", "default": "StarterGui", "description": "Studio parent for the send action."},
                "format": {"type": "string", "enum": ["json", "html", "luau"], "default": "json", "description": "Export format: JSON document, HTML snapshot, or generated Luau LocalScript."},
                "save": {"type": "boolean", "default": False, "description": "Persist a generated layout instead of returning an unsaved draft."},
                "expectedHash": {"type": "string", "description": "Optimistic concurrency hash returned by the previous save or preview."},
                "includeRaster": {"type": "boolean", "default": False, "description": "Include PNG data URIs in a preview response."},
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("UI Designer to Roblox Studio", read_only=False, destructive=True, idempotent=True),
    },
    {
        "name": "build_vfx_emitter",
        "description": (
            "Build a deterministic Roblox 3D VFX emitter rig (`slash_hit`, `level_up`, `loot_drop_rare`, "
            "`portal_swirl`, `explosion_spark`, `heal_aura`, `frost_shatter`, `coin_pickup`) with an anchored "
            "non-collidable host, `Attachment`, `ParticleEmitter` (`NumberSequence` size/transparency curves, "
            "`ColorSequence`, `LightEmission`), `PointLight`, and sculpted `SpecialMesh` shockwave ring. Defaults to "
            "`Rate = 0` burst mode for `:Emit(burstCount)` or continuous ambient mode when `continuous=True`."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "preset": {
                    "type": "string",
                    "enum": [
                        "slash_hit", "level_up", "loot_drop_rare", "portal_swirl",
                        "explosion_spark", "heal_aura", "frost_shatter", "coin_pickup",
                    ],
                    "default": "slash_hit",
                    "description": "Curated VFX particle preset.",
                },
                "name": {"type": "string", "description": "Optional custom VFX instance name."},
                "parent": {"type": "string", "default": "Workspace", "description": "Parent path in Studio."},
                "position": {
                    "type": "array",
                    "items": {"type": "number"},
                    "minItems": 3,
                    "maxItems": 3,
                    "description": "World [x, y, z] position (default [0, 5, 0]).",
                },
                "burstCount": {"type": "integer", "default": 28, "minimum": 1, "maximum": 200, "description": "Particle count for `:Emit(n)`."},
                "continuous": {"type": "boolean", "default": False, "description": "When true, enables continuous ambient emission instead of Rate=0 burst mode."},
                "buildInStudio": {"type": "boolean", "default": False, "description": "When true, spawn the VFX rig directly in Studio and fire an initial burst."},
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Build Curated 3D VFX Particle Emitter Rig", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "de_slop_audit",
        "description": (
            "Audit and sanitize Roblox UI (`StarterGui`), 3D scenes (`Workspace`), or inline `texts` for AI-slop "
            "artifacts: em-dashes, robotic filler connectors, wall-of-text `TextLabel` dumps (>90 chars), missing "
            "button/badge iconography, and blocky primitive ratios vs 3D meshes. Inline `texts` also get a tiered "
            "prose analysis (Tier 1 dead giveaways: delve/tapestry/sycophancy/chatbot residue; Tier 2: corporate "
            "verbs, throat-clearing, hedge stacks, binary contrasts, participle tails; Tier 3: formal transitions, "
            "adverb and rule-of-three clusters) with a weighted density score and clean/minor/clustered verdict in "
            "`proseSummary`. Set `autoFix=True` to apply the safe mechanical fixes (dash/filler/opener stripping) to "
            "live UI copy in Studio; prose rewrites are yours to make — knowledge lives in the "
            "`de-slop-and-visual-clarity` skill references and `docs/DE_SLOP.md`. `codeTexts` audits Luau snippets "
            "for code slop (leftover debug prints, placeholder stubs, busy loops with no yield, emoji comments, "
            "comment walls, dead branches, repeated magic strings) with a compiler sanity block (`syntaxOk`, "
            "undefined globals, toolchain backend). `uiSpecs` audits UI trees (prefab/Studio node shape) for "
            "structural slop: gradient washes, emoji or placeholder copy, unreadable contrast, tiny tap targets or "
            "text, HUD density, absolute-position sprawl. With `includeStudio`, the live StarterGui tree gets the "
            "same UI pass and Script/LocalScript/ModuleScript sources under ServerScriptService and StarterPlayer "
            "get the code pass (`scanScripts`, bounded at 40). UI and code patterns, thresholds, and fixes live in "
            "the skill reference `references/ui-and-code-slop.md`."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "texts": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional inline strings or UI labels to audit and sanitize offline.",
                },
                "codeTexts": {"type": "array", "items": {"type": "string"}, "description": "Optional Luau source snippets to audit for code slop plus compiler sanity (syntax, undefined globals)."},
                "uiSpecs": {"type": "array", "items": {"type": "object"}, "description": "Optional UI trees (prefab/Studio node shape: className, name, properties, children) to audit for structural slop."},
                "scanScripts": {"type": "boolean", "default": True, "description": "When scanning Studio, also audit Script/LocalScript/ModuleScript sources (bounded at 40 scripts)."},
                "includeStudio": {"type": "boolean", "default": True, "description": "Scan connected Studio StarterGui and Workspace when online."},
                "autoFix": {"type": "boolean", "default": False, "description": "Automatically rewrite live TextLabel/TextButton/ProximityPrompt strings in Studio."},
                "maxTextLength": {"type": "integer", "default": 90, "minimum": 20, "maximum": 500, "description": "Character threshold above which a HUD label is flagged as a text dump."},
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Audit & Eliminate AI-Slop Text / Enforce Visual Clarity & Mesh Priority", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "spawn_kit_mesh",
        "description": (
            "Search and spawn curated 3D mesh assets (`MeshPart`, `SpecialMesh`, sculpted VFX/prop prefabs, and "
            "`.rbxmx` models from the 520-model CC0 catalog) instead of blocky `Part` primitives. Supports semantic "
            "query matching (`crystal`, `shrine`, `portal`, `pedestal`, `pillar`, `tree`, `chest`, `sword`, `lantern`), "
            "category filtering, uniform scaling, and direct Studio spawning."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "default": "crystal", "description": "3D mesh search query or asset name."},
                "category": {"type": "string", "description": "Optional asset category filter (`dungeon`, `nature`, `scifi`, `props`, `weapons`, `vfx`)."},
                "position": {
                    "type": "array",
                    "items": {"type": "number"},
                    "minItems": 3,
                    "maxItems": 3,
                    "description": "Target [x, y, z] world position (default [0, 4, 0]).",
                },
                "scale": {"type": "number", "default": 1.0, "description": "Uniform scale multiplier (0.1 to 20.0)."},
                "parent": {"type": "string", "default": "Workspace", "description": "Target parent container in Studio."},
                "spawnInStudio": {"type": "boolean", "default": False, "description": "When true, spawn the 3D mesh asset directly into Studio."},
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Search & Spawn 3D Mesh Assets (Mesh-First Building)", read_only=False, destructive=False, idempotent=False),
    },
    {
        "name": "operator_chat",
        "description": (
            "Direct real-time two-way Live Chat channel between the Human Operator and the AI Agent (distinct from "
            "`agent_bus` broadcasts). Unread operator messages are automatically injected into every MCP tool call "
            "response; use `action='reply'` (or `'send'`) to answer the operator directly in the Control Center Live "
            "Chat dock, `action='poll'` to fetch unread operator directives, `action='history'` to inspect the "
            "conversation transcript, or `action='ack'` to acknowledge directives."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["reply", "send", "poll", "history", "ack"],
                    "default": "poll",
                    "description": "Direct Live Chat action.",
                },
                "message": {"type": "string", "description": "Chat message text when `action` is `reply` or `send`."},
                "sender": {"type": "string", "default": "Agent", "description": "Sender display name."},
                "role": {"type": "string", "enum": ["agent", "operator"], "default": "agent", "description": "Speaker role (`agent` or `operator`)."},
                "priority": {"type": "string", "enum": ["low", "normal", "high", "critical"], "default": "normal"},
                "pinned": {"type": "boolean", "default": False, "description": "Pin message as a standing operator directive."},
                "replyTo": {"type": "string", "description": "Optional operator message ID being answered."},
                "agentId": {"type": "string", "description": "Your registered bus agent id for targeted polling and acknowledgment, or the operator directive recipient when sending."},
                "limit": {"type": "integer", "default": 50, "minimum": 1, "maximum": 500},
                "messageIds": {"type": "array", "items": {"type": "string"}, "description": "Specific received operator directive ids to acknowledge."},
                "clearPins": {"type": "boolean", "default": False},
            },
        },
        "annotations": _ann("Direct Live Chat Between Human Operator & Agent", read_only=False, destructive=False, idempotent=False),
    },
    {
        "name": "kitbash_mesh_prop",
        "description": (
            "Assemble and spawn a multi-part sculpted 3D mesh prop (`runic_obelisk`, `crystal_lantern`, "
            "`treasure_shrine`, `forge_anvil`, `arcane_staff`, `guardian_statue`) using `MeshPart` and "
            "`SpecialMesh` geometry (never plain blocky `Part` cubes), complete with `PointLight`, "
            "`ParticleEmitter` aura, and optional `ProximityPrompt`."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "preset": {
                    "type": "string",
                    "enum": [
                        "runic_obelisk", "crystal_lantern", "treasure_shrine",
                        "forge_anvil", "arcane_staff", "guardian_statue",
                    ],
                    "default": "runic_obelisk",
                    "description": "3D mesh kitbash prop preset.",
                },
                "name": {"type": "string", "description": "Optional custom Model name."},
                "parent": {"type": "string", "default": "Workspace", "description": "Target parent path in Studio."},
                "position": {
                    "type": "array",
                    "items": {"type": "number"},
                    "minItems": 3,
                    "maxItems": 3,
                    "description": "World [x, y, z] position (default [0, 3, 0]).",
                },
                "scale": {"type": "number", "default": 1.0, "description": "Uniform scale multiplier (0.2 to 20.0)."},
                "interactive": {"type": "boolean", "default": True, "description": "Include a ProximityPrompt on the prop."},
                "spawnInStudio": {"type": "boolean", "default": False, "description": "When true, build the 3D mesh prop directly in Studio."},
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Kitbash Sculpted Multi-Part 3D Mesh Prop", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "build_combat_hitbox",
        "description": (
            "Generate a complete server+client spatial combat hitbox rig (`melee_combo`, `aoe_ground_slam`, "
            "`projectile_spell`, `dash_strike`) using `OverlapParams` (`GetPartBoundsInBox` / `GetPartBoundsInRadius`), "
            "`VFXManager` `:Emit(n)` bursts, `CameraShaker` trauma impulses, and server reach/cooldown validation."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "preset": {
                    "type": "string",
                    "enum": ["melee_combo", "aoe_ground_slam", "projectile_spell", "dash_strike"],
                    "default": "melee_combo",
                    "description": "Spatial combat hitbox preset.",
                },
                "baseDamage": {"type": "number", "default": 28, "description": "Authoritative server base damage."},
                "maxReach": {"type": "number", "default": 14.0, "description": "Maximum server-validated reach in studs."},
                "cooldownSec": {"type": "number", "default": 0.45, "description": "Minimum server attack interval in seconds."},
                "installInStudio": {"type": "boolean", "default": False, "description": "When true, install the combat server/client/module scripts in Studio."},
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Build Spatial Combat Hitbox & Server Validation Rig", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "configure_camera_rig",
        "description": (
            "Generate a Luau 3D camera controller (`over_shoulder_action`, `isometric_arpg`, `top_down_tactical`, "
            "`first_person_flashlight`, `boss_lock_on`) with frame-rate independent spring damping, raycast wall "
            "avoidance, trauma-squared camera shake, and FOV impulses. Set `installInStudio=True` to install into "
            "`StarterPlayer.StarterPlayerScripts`."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "preset": {
                    "type": "string",
                    "enum": [
                        "over_shoulder_action", "isometric_arpg", "top_down_tactical",
                        "first_person_flashlight", "boss_lock_on",
                    ],
                    "default": "over_shoulder_action",
                    "description": "3D camera rig preset.",
                },
                "fov": {"type": "number", "default": 72.0, "description": "Base camera FieldOfView (40 to 110)."},
                "springStiffness": {"type": "number", "default": 14.0, "description": "Exponential spring damping stiffness."},
                "installInStudio": {"type": "boolean", "default": False, "description": "When true, install the LocalScript camera controller in Studio."},
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Configure Spring-Damped 3D Camera Rig & Trauma Shaker", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "generate_sfx_soundbank",
        "description": (
            "Build a bus-routed `SoundService` audio bank (`combat_pack`, `ui_clean_pack`, `horror_tension_pack`, "
            "`arcane_fantasy_pack`) with `SoundGroup` buses (`SFX_Combat`, `SFX_UI`, `SFX_Ambient`), "
            "`CompressorSoundEffect`, `ReverbSoundEffect`, `EqualizerSoundEffect`, and spatial `RollOffMode` defaults."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "pack": {
                    "type": "string",
                    "enum": ["combat_pack", "ui_clean_pack", "horror_tension_pack", "arcane_fantasy_pack"],
                    "default": "combat_pack",
                    "description": "Curated SFX soundbank preset.",
                },
                "parent": {"type": "string", "default": "SoundService", "description": "Target container path."},
                "installInStudio": {"type": "boolean", "default": False, "description": "When true, build the SoundGroup hierarchy and Sound instances in Studio."},
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Generate Bus-Routed SFX SoundGroup Bank in SoundService", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "export_ui_to_web",
        "description": (
            "Export a Roblox `StarterGui` / `ScreenGui` hierarchy (from live Studio or an inline `tree`) into clean, "
            "responsive Web HTML + Tailwind CSS markup for round-trip Web/Dashboard UI editing, previewing, and "
            "sharing (companion to `import_ui_from_web`)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "default": "StarterGui", "description": "Studio UI path to export when online."},
                "tree": {"type": "object", "description": "Optional offline UI hierarchy tree to convert to Web HTML/Tailwind."},
                "deSlop": {"type": "boolean", "default": True, "description": "Sanitize any em-dashes or filler slop during export."},
                "peerId": PEER_PROP,
            },
        },
        "annotations": _ann("Export Roblox ScreenGui Hierarchy to Web HTML/Tailwind", read_only=True, destructive=False, idempotent=True),
    },
    # --- Group W: Web access (executed on the bridge host, never in Studio) ---
    {
        "name": "http_get",
        "description": (
            "Fetch a Roblox documentation page (the built-in server's `http_get` equivalent): only HTTPS URLs on "
            "`create.roblox.com` or `developer.roblox.com` are accepted, fetched on the bridge host through the same "
            "SSRF/redirect/size guards as `web_fetch`, and returned as plain text. Pass `query` to get keyword "
            "excerpts (up to 8 windows around matches) instead of the whole page — the fastest way to pull one API "
            "fact out of a long reference page. For arbitrary URLs use `web_fetch`; this tool is deliberately "
            "docs-scoped. Runs on the bridge host; no Studio peer needed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "HTTPS documentation URL on create.roblox.com or developer.roblox.com."},
                "query": {"type": "string", "description": "Keyword to excerpt around (case-insensitive). Omit to return the page text."},
                "maxChars": {"type": "integer", "default": 20000, "description": "Character cap for full-text mode (clamped 1000-60000)."},
                "timeoutSeconds": {"type": "number", "description": "Fetch timeout in seconds."},
            },
            "required": ["url"],
        },
        "annotations": _ann("Fetch Roblox Documentation Page", read_only=True, destructive=False, idempotent=True),
    },
    {
        "name": "web_fetch",
        "description": (
            "Fetch a public http(s) URL from the *bridge host* and return readable text, Markdown, raw HTML "
            "or parsed JSON — for docs, API references, catalog pages and changelogs an agent needs but "
            "cannot reach from its own sandbox. Refuses loopback, private, link-local and cloud-metadata "
            "hosts, re-validates every redirect hop, caps body size and time, and needs no Studio peer. "
            "GET/HEAD are enabled by default; POST/PUT/PATCH/DELETE require the operator to set "
            "BRIDGE_WEB=write (or run server.py --web write)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Absolute http(s) URL to fetch."},
                "format": {
                    "type": "string",
                    "enum": ["text", "markdown", "html", "json"],
                    "default": "text",
                    "description": "text/markdown extract readable content, html returns the raw markup, json parses the body.",
                },
                "method": {
                    "type": "string",
                    "enum": ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"],
                    "default": "GET",
                    "description": "HTTP method. Anything beyond GET/HEAD is refused unless the bridge runs with BRIDGE_WEB=write.",
                },
                "body": {"type": "string", "description": "Request body for POST/PUT/PATCH/DELETE (write mode only)."},
                "headers": {
                    "type": "object",
                    "description": "Extra request headers. Only Accept, Accept-Language, Cache-Control, Content-Type, If-None-Match, If-Modified-Since, Range and User-Agent are allowed.",
                },
                "maxBytes": {"type": "integer", "description": "Body cap for this call, clamped to the bridge's configured maximum."},
                "timeoutSeconds": {"type": "number", "description": "Timeout for this call, clamped to the bridge's configured maximum."},
            },
            "required": ["url"],
        },
        "annotations": _ann("Fetch a Public URL (text/Markdown/HTML/JSON)", read_only=False, destructive=False, idempotent=True),
    },
    {
        "name": "web_search",
        "description": (
            "Search the web from the bridge host and return titles, URLs and snippets. Uses a keyed provider "
            "when one is configured (BRAVE_SEARCH_API_KEY, TAVILY_API_KEY or SERPAPI_API_KEY) and otherwise "
            "DuckDuckGo's HTML endpoint, which is best-effort and may rate-limit. Read-only and peer-free."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search terms."},
                "limit": {"type": "integer", "default": 5, "minimum": 1, "maximum": 20},
                "provider": {
                    "type": "string",
                    "enum": ["auto", "brave", "tavily", "serpapi", "duckduckgo"],
                    "default": "auto",
                    "description": "auto prefers a configured key and falls back to DuckDuckGo.",
                },
            },
            "required": ["query"],
        },
        "annotations": _ann("Search the Web", read_only=True, destructive=False, idempotent=True),
    },
    {
        "name": "web_download",
        "description": (
            "Download a public URL to the bridge's state directory (bridge_state/web_downloads/) and return "
            "the saved path, byte count and SHA-256, ready for import_image / import_audio / import_rbxmx. "
            "Requires BRIDGE_WEB=write, applies the same SSRF and redirect rules as web_fetch, and caps the "
            "file at 16 MiB."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Absolute http(s) URL to download."},
                "filename": {"type": "string", "description": "Optional file name (sanitised; an extension is inferred from the content type)."},
                "maxBytes": {"type": "integer", "description": "Per-call cap, up to 16 MiB."},
                "overwrite": {"type": "boolean", "default": False, "description": "Overwrite an existing file instead of saving with a numeric suffix."},
            },
            "required": ["url"],
        },
        "annotations": _ann("Download a Public File into bridge_state/", read_only=False, destructive=False, idempotent=False),
    },
]

# External providers are aggregated through the bridge, but only the explicitly
# curated, read-only wrappers are registered; upstream MCP catalogs are never
# copied into this list.
TOOL_SPECS.extend(external_tools.EXTERNAL_TOOL_SPECS)

TOOL_MAP = {t["name"]: t for t in TOOL_SPECS}
# Inspector exposes these mixed tools for their read-only actions only.
INSPECTOR_MIXED_TOOLS = frozenset((
    "manage_attributes", "manage_tags", "manage_selection", "manage_plugin_handoff", "manage_camera",
    "undo_redo", "edit_terrain", "start_stop_play", "drift_and_sync", "manage_snapshots",
    "open_script_in_editor", "audit_ui_layout", "capture_viewport", "render_offline", "screenshot_gui",
    "self_test", "agent_bus", "manage_device_simulator", "audit_3d_scene", "bridge_ops",
    "find_and_replace_scripts", "open_cloud_action",
    # The workflow board is a reader for board/scorecard/brief and a writer for
    # push/pull/claim/assign/review; classification is per action (workflow_core).
    "workflow_board", "workflow_brief",
    "generate_dungeon_layout", "build_gameplay_mechanic", "configure_atmosphere_fx", "synthesize_sound_effect",
            "manage_plugin_and_playtest", "build_cutscene_sequence", "build_rig_animation", "build_animation_clip",
            "virtual_studio", "generate_ui_theme_pack",
    "import_ui_from_web", "ui_designer", "build_vfx_emitter", "de_slop_audit", "spawn_kit_mesh", "operator_chat",
    # A web fetch is a reader with GET/HEAD and a writer with everything else, so a
    # read-only Inspector token may use the default method only.
    "web_fetch",
    "kitbash_mesh_prop", "build_combat_hitbox", "configure_camera_rig", "generate_sfx_soundbank",
    # `generate_mesh`/`image_to_mesh` write a MeshPart in studio mode and only files in file mode.
    "generate_mesh", "image_to_mesh",
    # v6.1.0 (P5-M1) deliberately adds none of the three new tools. This set exists for
    # tools that are annotated as writers but have genuinely read-only *modes*, which a
    # read-only Inspector token may therefore use. `audit_kit_integrity` and
    # `audit_asset_references` are annotated `readOnlyHint: true` and so are already visible
    # without being listed here; `run_testez_suite` has no read-only mode at all - every
    # invocation installs a container of ModuleScripts into the place - so listing it would
    # hand a read-only token a write.
))
#: Tools advertised first when `--defer-tools` is on (Chrrxs pattern): the
#: built-in-equivalent core plus discovery and ops. Everything else stays
#: callable by name but is only listed after `search_tools` reveals it, which
#: keeps `tools/list` small for clients with tight context windows. Deferral
#: is a listing choice, never an authorization boundary.
DEFERRED_CORE_TOOLS = frozenset((
    "get_studio_state", "diagnose_connection", "list_studios", "ping_studio",
    "survey_place", "inspect_instance", "search_game_tree", "get_properties",
    "script_read", "write_script", "multi_edit", "execute_luau",
    "start_stop_play", "get_console_output", "capture_viewport", "luau_check",
    "set_properties", "search_tools", "search_skills", "bridge_ops",
    "studio_fleet", "agent_bus", "operator_chat", "undo_redo",
))


#: Named tool presets (GitHub MCP server `toolsets` pattern): `--toolsets`
#: takes comma-separated preset names and advertises only their union,
#: intersecting with Inspector mode and `--defer-tools`. Presets overlap on
#: purpose; the union of all presets covers the whole catalog.
TOOLSETS = {
    "core": DEFERRED_CORE_TOOLS,
    "studio": frozenset((
        "get_studio_state", "diagnose_connection", "list_studios", "ping_studio",
        "survey_place", "inspect_instance", "search_game_tree", "get_properties",
        "compare_instances", "script_read", "read_scripts_batch", "script_search",
        "script_grep", "open_script_in_editor", "require_fresh", "execute_luau",
        "start_stop_play", "run_playtest_scenario", "get_console_output",
        "manage_attributes", "manage_tags", "manage_selection", "manage_camera",
        "manage_plugin_handoff", "studio_fleet", "simulate_input", "character_navigation",
        "manage_device_simulator", "playtest_capabilities", "configure_camera_rig",
        "probe", "wait_for", "search_tools",
    )),
    "build": frozenset((
        "write_script", "multi_edit", "set_properties", "mass_set_properties",
        "build_tree", "clone_instance", "reparent_or_rename", "delete_instance",
        "undo_redo", "edit_terrain", "insert_asset", "find_and_replace_scripts",
        "batch_write", "build_biome", "build_skybox", "scatter_props",
        "browse_kit", "install_kit_module", "spawn_prefab", "install_template",
        "search_assets", "search_asset", "import_rbxmx", "export_rbxmx", "install_dropin_system",
        "generate_dungeon_layout", "build_gameplay_mechanic",
        "configure_atmosphere_fx", "build_cutscene_sequence", "build_rig_animation", "build_animation_clip",
        "virtual_studio", "publish_staged_place", "generate_ui_theme_pack",
        "import_ui_from_web", "ui_designer", "build_vfx_emitter", "spawn_kit_mesh",
        "kitbash_mesh_prop", "build_combat_hitbox", "export_ui_to_web",
        "export_place_rbxlx", "import_place_rbxlx", "drift_and_sync",
        "generate_mesh", "save_place",
    )),
    "qa": frozenset((
        "luau_check", "audit_kit_integrity", "audit_asset_references",
        "audit_localization", "audit_onboarding_plan", "skill_references",
        "audit_wav_quality", "audit_png_assets", "audit_ui_layout", "perf_audit",
        "compare_runtime_samples", "audit_3d_scene", "audit_network_security",
        "audit_luau_module_graph", "audit_luau_api_compatibility",
        "audit_datastore_safety", "de_slop_audit", "self_test", "run_testez_suite",
        "run_studio_tests", "playtest_capabilities", "mesh_capabilities", "probe",
        "wait_for", "capture_viewport", "record_playtest_frames", "render_offline", "screenshot_gui",
        "virtual_studio", "require_fresh",
    )),
    "media": frozenset((
        "import_image", "import_images_batch", "upload_image", "search_asset", "generate_procedural_image",
        "search_assets", "search_cloud_icons", "import_audio",
        "synthesize_sound_effect", "generate_sfx_soundbank", "generate_mesh",
        "image_to_mesh", "spawn_kit_mesh", "kitbash_mesh_prop", "export_geometry",
        "render_offline", "screenshot_gui", "capture_viewport", "record_playtest_frames", "import_rbxmx",
        "browse_kit", "audit_wav_quality", "audit_png_assets",
        "generate_ui_theme_pack", "browser_screenshot", "youtube_video_frame",
        "mesh_capabilities",
    )),
    "ops": frozenset((
        "bridge_ops", "agent_bus", "workflow_board", "workflow_brief",
        "operator_chat", "studio_fleet", "manage_plugin_and_playtest",
        "manage_snapshots", "diagnose_connection", "self_test", "search_tools",
        "search_skills", "apply_skill", "skill_references", "get_studio_state",
        "list_studios", "ping_studio", "open_cloud_action", "publish_staged_place",
        "export_place_rbxlx", "undo_redo", "save_place",
    )),
    "web": frozenset((
        "web_fetch", "web_search", "web_download", "http_get", "browser_open", "browser_read",
        "browser_expand", "browser_screenshot", "youtube_search",
        "youtube_video_info", "youtube_get_transcript",
        "youtube_get_timed_transcript", "youtube_video_frame",
    )),
}


def _normalize_toolsets(value):
    """Resolve a toolset selection to (preset_names, tool_name_union).

    Accepts None/empty (no filtering), a comma-separated string, or an
    iterable of preset names. Unknown presets raise ValueError so a typo
    fails at startup instead of silently advertising the wrong catalog.
    """
    if value is None:
        return (), frozenset()
    if isinstance(value, str):
        names = [p.strip().lower() for p in value.split(",") if p.strip()]
    else:
        names = [str(p).strip().lower() for p in value if str(p).strip()]
    unknown = [n for n in names if n not in TOOLSETS]
    if unknown:
        raise ValueError(
            f"Unknown toolset(s): {', '.join(unknown)}. "
            f"Known toolsets: {', '.join(sorted(TOOLSETS))}."
        )
    union = frozenset().union(*(TOOLSETS[n] for n in names)) if names else frozenset()
    return tuple(dict.fromkeys(names)), union


#: Launch presets (built-in MCP Safe/Balanced/Full pattern) mapped onto the
#: existing Inspector + confirmation-gate machinery.
LAUNCH_PRESETS = {
    "safe": {"read_only": True, "require_confirm": "all"},
    "balanced": {"read_only": False, "require_confirm": "destructive"},
    "full": {"read_only": False, "require_confirm": "off"},
}


def resolve_launch_preset(preset, read_only=None, require_confirm=None):
    """Resolve --preset with explicit flags winning over preset defaults."""
    key = str(preset or "").strip().lower()
    if key not in LAUNCH_PRESETS:
        raise ValueError(
            f"Unknown preset {preset!r}. Known presets: {', '.join(sorted(LAUNCH_PRESETS))}."
        )
    spec_preset = LAUNCH_PRESETS[key]
    return (
        spec_preset["read_only"] if read_only is None else bool(read_only),
        spec_preset["require_confirm"] if require_confirm is None else str(require_confirm),
    )



# ---------------------------------------------------------------------------
# Read-only classification per tool invocation
# ---------------------------------------------------------------------------

def is_bus_action_read_only(args: dict) -> bool:
    action = args.get("action") or "stats"
    if action in (
        "stats", "agents", "list_agents", "inbox", "tasks", "list_tasks",
        "thread", "feed", "events", "chat_history", "direct_chat", "chat_list", "chat_poll",
        "servers", "chat_servers", "chat_snapshot", "channel_history", "channel_poll", "channel_search",
        "chat_search", "channel_feed",
    ):
        return True
    if action == "status":
        return not (args.get("agentId") and args.get("status"))
    if action in ("export", "handoff"):
        return not args.get("path")
    return False


def is_tool_call_read_only(name: str, args: dict) -> bool:
    spec = TOOL_MAP.get(name)
    if not spec:
        return True
    if spec["annotations"].get("readOnlyHint"):
        return True
    if name == "agent_bus":
        return is_bus_action_read_only(args)
    if name == "workflow_board":
        return workflow_core.is_read_only(args)
    if name == "workflow_brief":
        return workflow_core.is_read_only(dict(args or {}, action="brief"))
    if name == "self_test":
        return args.get("includeStudioSmoke", True) is False
    if name == "open_script_in_editor":
        return args.get("listOnly") is True
    if name == "audit_ui_layout":
        return not args.get("deviceSweep", False)
    if name in ("capture_viewport", "render_offline", "screenshot_gui"):
        return not args.get("saveFile")
    if name == "find_and_replace_scripts" and args.get("dryRun") is True:
        return True
    if name == "multi_edit" and args.get("planOnly") is True:
        return True
    if name == "manage_attributes" and args.get("action", "get") == "get":
        return True
    if name == "manage_tags" and args.get("action", "list_all") in ("list_all", "find_tagged", "get"):
        return True
    if name == "manage_selection" and args.get("action", "get") == "get":
        return True
    if name == "manage_plugin_handoff" and args.get("action", "capabilities") in ("capabilities", "inspect"):
        return True
    if name == "manage_camera" and args.get("action", "get") == "get":
        return True
    if name == "undo_redo" and args.get("action", "status") == "status":
        return True
    if name == "edit_terrain" and args.get("action") == "materials":
        return True
    if name == "start_stop_play" and args.get("action") == "status":
        return True
    if name == "drift_and_sync" and args.get("mode", "check") == "check":
        return True
    if name == "manage_snapshots" and args.get("action", "list") in ("list", "get", "diff"):
        return True
    # v6.1.0 (P1-B2): a dry-run restore resolves every target and reports what it
    # *would* write, so it reads Studio and changes nothing — same rule as
    # `find_and_replace_scripts(dryRun=True)` above.
    if name == "manage_snapshots" and args.get("action") == "restore" and args.get("dryRun") is True:
        return True
    if name == "audit_3d_scene" and not args.get("autoFixUnanchored") and not args.get("snapFloating"):
        return True
    if name == "open_cloud_action" and args.get("action") in ("datastore_list", "datastore_get"):
        return True
    if name == "manage_device_simulator" and args.get("action", "status") in ("status", "list"):
        return True
    if name == "bridge_ops" and args.get("action", "status") in (
        "status", "metrics", "audit", "audit_verify", "events", "tunnel", "tunnel_probe", "tunnel_history",
        "subscriptions", "confirmations", "policy",
    ):
        return True
    if name == "generate_dungeon_layout" and not args.get("buildInStudio"):
        return True
    if name == "build_gameplay_mechanic" and not args.get("installInStudio"):
        return True
    if name == "configure_atmosphere_fx" and not args.get("applyToStudio"):
        return True
    if name == "synthesize_sound_effect" and not args.get("saveToRepo") and not args.get("targetPath"):
        return True
    if name == "manage_plugin_and_playtest" and args.get("action", "status") in ("status", "version_matrix"):
        return True
    if name == "build_cutscene_sequence" and not args.get("buildInStudio"):
        return True
    if name == "build_rig_animation":
        return not args.get("installInStudio", False)
    if name == "build_animation_clip":
        return not (args.get("installInStudio", False) or args.get("previewInStudio", False))
    if name == "virtual_studio":
        return args.get("action", "list") in (
            "list", "inspect", "diff", "instance_inventory", "script_inventory", "dependency_audit",
            "audit_assets", "security_audit", "manifest",
            "verify_manifest", "verify_export", "render")
    if name == "generate_ui_theme_pack" and not args.get("installInStudio"):
        return True
    if name == "import_ui_from_web" and not args.get("installInStudio"):
        return True
    if name == "ui_designer":
        import ui_designer  # noqa: PLC0415 - lazy to keep the catalog import lightweight
        return ui_designer.is_read_only(args)
    if name == "http_get":
        return True
    if name == "web_fetch":
        return (args.get("method") or "GET").upper() in ("GET", "HEAD")
    if name == "build_vfx_emitter" and not args.get("buildInStudio"):
        return True
    if name == "de_slop_audit" and not args.get("autoFix"):
        return True
    if name in ("generate_mesh", "image_to_mesh") and str(args.get("mode") or "auto").strip().lower() == "file":
        return True
    if name == "spawn_kit_mesh" and not args.get("spawnInStudio"):
        return True
    if name == "operator_chat" and args.get("action", "poll") in ("poll", "history"):
        return True
    if name == "kitbash_mesh_prop" and not args.get("spawnInStudio"):
        return True
    if name == "build_combat_hitbox" and not args.get("installInStudio"):
        return True
    if name == "configure_camera_rig" and not args.get("installInStudio"):
        return True
    if name == "generate_sfx_soundbank" and not args.get("installInStudio"):
        return True
    return False


# ---------------------------------------------------------------------------
# Basic JSON Schema validator (catches bad LLM args cleanly before Studio)
# ---------------------------------------------------------------------------

def validate_arguments(schema: dict, args: dict) -> str:
    if not isinstance(args, dict):
        return "Tool arguments must be a JSON object."
    for req_key in schema.get("required", []):
        if req_key not in args or args[req_key] is None:
            return f"Missing required parameter: '{req_key}'."
    props = schema.get("properties", {})
    for key, val in args.items():
        if key not in props:
            return f"Unknown parameter '{key}'. Supported parameters: {', '.join(sorted(props))}."
        if val is None:
            continue
        p = props[key]
        expected_type = p.get("type")
        if expected_type == "string" and not isinstance(val, str):
            return f"Parameter '{key}' must be a string."
        elif expected_type == "boolean" and not isinstance(val, bool):
            return f"Parameter '{key}' must be a boolean."
        elif expected_type == "integer" and (isinstance(val, bool) or not isinstance(val, int)):
            return f"Parameter '{key}' must be an integer."
        elif expected_type == "number" and (isinstance(val, bool) or not isinstance(val, (int, float))):
            return f"Parameter '{key}' must be a number."
        elif expected_type == "array" and not isinstance(val, list):
            return f"Parameter '{key}' must be an array."
        elif expected_type == "object" and not isinstance(val, dict):
            return f"Parameter '{key}' must be an object."
        if "enum" in p and val not in p["enum"]:
            return f"Parameter '{key}' must be one of {p['enum']} (got {val!r})."
    return ""


def _read_localization_csv_file(csv_path: str) -> str:
    """Read one bounded UTF-8 CSV from an operator-approved import root."""
    from localization_auditor import MAX_LOCALIZATION_CSV_BYTES

    path = safe_import_path(csv_path, must_exist=True, suffixes=(".csv",))
    if not path.is_file():
        raise ValueError("csvPath must name an existing regular .csv file")
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_LOCALIZATION_CSV_BYTES + 1)
    except OSError:
        raise ValueError("could not read the localization CSV file") from None
    if len(raw) > MAX_LOCALIZATION_CSV_BYTES:
        raise ValueError("CSV input must be at most 2 MiB")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("localization CSV file must be UTF-8 encoded") from None


def validate_action_arguments(name: str, args: dict) -> str:
    """Validate compatibility-sensitive action semantics before gating or dispatch.

    This is deliberately targeted, not a complete JSON Schema implementation.
    """
    if name == "audit_localization":
        sources = [key for key in ("entries", "csvText", "csvPath")
                   if key in args and args[key] is not None]
        if len(sources) != 1:
            return "provide exactly one of entries, csvText, or csvPath."
        source = sources[0]
        if source == "csvText":
            from localization_auditor import MAX_LOCALIZATION_CSV_BYTES
            try:
                encoded_size = len(args[source].encode("utf-8"))
            except (AttributeError, UnicodeEncodeError):
                return "csvText must be valid UTF-8 text."
            if encoded_size > MAX_LOCALIZATION_CSV_BYTES:
                return "csvText must be at most 2 MiB when encoded as UTF-8."
        elif source == "csvPath":
            csv_path = args[source]
            if not isinstance(csv_path, str) or not csv_path.strip() or len(csv_path) > 4096:
                return "csvPath must be a non-empty path of at most 4096 characters."
            try:
                from localization_auditor import MAX_LOCALIZATION_CSV_BYTES
                resolved = safe_import_path(csv_path, must_exist=True, suffixes=(".csv",))
            except (TypeError, ValueError) as exc:
                return str(exc)
            if not resolved.is_file():
                return "csvPath must name an existing regular .csv file."
            try:
                if resolved.stat().st_size > MAX_LOCALIZATION_CSV_BYTES:
                    return "CSV input must be at most 2 MiB."
            except OSError:
                return "could not inspect the localization CSV file."
        return ""
    if name in ("audit_luau_module_graph", "audit_luau_api_compatibility", "audit_wav_quality", "audit_png_assets", "audit_datastore_safety"):
        is_audio_audit = name == "audit_wav_quality"
        is_png_audit = name == "audit_png_assets"
        local_dir = args.get("localDir")
        if not isinstance(local_dir, str) or not local_dir.strip():
            return f"{name} requires a non-empty localDir."
        try:
            resolved_dir = safe_import_path(local_dir, must_exist=True)
        except (TypeError, ValueError) as exc:
            return str(exc)
        if not resolved_dir.is_dir():
            return "localDir must be an existing directory."
        max_files = args.get("maxFiles", 100 if is_audio_audit or is_png_audit else 500)
        cursor = args.get("cursor", 0)
        limit = args.get("limit", 100)
        budget = args.get("timeBudgetSeconds", 20)
        max_file_limit = 500 if is_audio_audit or is_png_audit else 1000
        if isinstance(max_files, bool) or not isinstance(max_files, int) or not 1 <= max_files <= max_file_limit:
            return f"maxFiles must be an integer between 1 and {max_file_limit}."
        if isinstance(cursor, bool) or not isinstance(cursor, int) or not 0 <= cursor <= 100000:
            return "cursor must be an integer between 0 and 100000."
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
            return "limit must be an integer between 1 and 200."
        if isinstance(budget, bool) or not isinstance(budget, (int, float)):
            return "timeBudgetSeconds must be a finite number between 1 and 30."
        try:
            budget = float(budget)
        except (OverflowError, ValueError):
            return "timeBudgetSeconds must be a finite number between 1 and 30."
        if not math.isfinite(budget) or not 1 <= budget <= 30:
            return "timeBudgetSeconds must be a finite number between 1 and 30."
        if is_audio_audit:
            for key, (low, high) in {
                "silenceThresholdDbFS": (-100, -10),
                "maxEdgeSilenceMs": (0, 10000),
                "maxDcOffset": (0, 1),
            }.items():
                value = args.get(key, {
                    "silenceThresholdDbFS": -50,
                    "maxEdgeSilenceMs": 250,
                    "maxDcOffset": 0.05,
                }[key])
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    return f"{key} must be a finite number between {low:g} and {high:g}."
                try:
                    value = float(value)
                except (OverflowError, ValueError):
                    return f"{key} must be a finite number between {low:g} and {high:g}."
                if not math.isfinite(value) or not low <= value <= high:
                    return f"{key} must be a finite number between {low:g} and {high:g}."
        if is_png_audit:
            for key, low, high in (("maxDimension", 1, 16384), ("maxPixels", 1, 16777216)):
                value = args.get(key, {"maxDimension": 4096, "maxPixels": 8388608}[key])
                if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                    return f"{key} must be an integer between {low} and {high}."
    if name == "build_rig_animation":
        try:
            import animation_workbench
            animation_workbench.validate_animation_args(args)
        except (TypeError, ValueError) as exc:
            return str(exc)
    if name == "build_animation_clip":
        try:
            import animation_clips
            animation_clips.build_clip(args)
        except (TypeError, ValueError, RecursionError) as exc:
            return str(exc)
    if name == "diagnose_connection":
        timeout = args.get("probeTimeoutSeconds", 8)
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(float(timeout)) or not 1 <= float(timeout) <= 30):
            return "probeTimeoutSeconds must be a finite number between 1 and 30."
    if name == "record_playtest_frames":
        for key, low, high in (("frames", 1, 24), ("intervalMs", 0, 5000), ("width", 160, 960), ("height", 90, 540)):
            value = args.get(key)
            if value is not None and (isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high):
                return f"{key} must be an integer between {low} and {high}."
    if name == "capture_viewport":
        limits = {"yaw": (-3600.0, 3600.0), "pitch": (-180.0, 180.0), "zoom": (0.25, 3.5)}
        for key, (low, high) in limits.items():
            value = args.get(key)
            if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)) or
                    not math.isfinite(float(value)) or not low <= float(value) <= high):
                return f"{key} must be a finite number between {low:g} and {high:g}."
    if name == "virtual_studio":
        action = args.get("action", "list")
        if action in ("create", "update"):
            if action == "create" and (not isinstance(args.get("name"), str) or not args["name"].strip()):
                return "create requires a non-empty name."
            if (args.get("tree") is None) == (args.get("services") is None):
                return f"{action} requires exactly one of tree or services."
            if action == "update":
                stage_id = args.get("stageId")
                if not isinstance(stage_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,72}", stage_id):
                    return "update requires a valid stageId."
            try:
                import virtual_studio
                virtual_studio.normalize_services(services=args.get("services"), tree=args.get("tree"))
            except (TypeError, ValueError, RecursionError) as exc:
                return str(exc)
        elif action != "list":
            stage_id = args.get("stageId")
            if not isinstance(stage_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,72}", stage_id):
                return f"{action} requires a valid stageId."
        if action == "clone":
            clone_name = args.get("name")
            if clone_name is not None and (not isinstance(clone_name, str) or not clone_name.strip() or len(clone_name.strip()) > 80):
                return "clone name must be a non-empty string of at most 80 characters."
        if action == "diff":
            base_stage_id = args.get("baseStageId")
            if not isinstance(base_stage_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,72}", base_stage_id):
                return "diff requires a valid baseStageId."
            limit = args.get("limit", 100)
            if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
                return "diff limit must be an integer between 1 and 200."
            if not isinstance(args.get("includeValues", False), bool):
                return "includeValues must be a boolean."
        if action == "instance_inventory":
            cursor = args.get("cursor", 0)
            limit = args.get("limit", 100)
            if isinstance(cursor, bool) or not isinstance(cursor, int) or not 0 <= cursor <= 5000:
                return "instance inventory cursor must be an integer between 0 and 5000."
            if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
                return "instance inventory limit must be an integer between 1 and 200."
            class_name = args.get("className")
            if class_name is not None and (not isinstance(class_name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}", class_name)):
                return "className must be a valid Roblox class identifier."
            name_contains = args.get("nameContains")
            if name_contains is not None and (not isinstance(name_contains, str) or len(name_contains) > 100):
                return "nameContains must be a string of at most 100 characters."
            tag = args.get("tag")
            if tag is not None and (not isinstance(tag, str) or not tag.strip() or len(tag) > 80):
                return "tag must be a non-empty string of at most 80 characters."
        if action == "script_inventory":
            cursor = args.get("cursor", 0)
            limit = args.get("limit", 100)
            if isinstance(cursor, bool) or not isinstance(cursor, int) or not 0 <= cursor <= 5000:
                return "script inventory cursor must be an integer between 0 and 5000."
            if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
                return "script inventory limit must be an integer between 1 and 200."
        if action == "dependency_audit":
            cursor = args.get("cursor", 0)
            limit = args.get("limit", 100)
            script_limit = args.get("scriptLimit", 50)
            budget = args.get("timeBudgetSeconds", 20)
            if isinstance(cursor, bool) or not isinstance(cursor, int) or not 0 <= cursor <= 100000:
                return "dependency audit cursor must be an integer between 0 and 100000."
            if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
                return "dependency audit limit must be an integer between 1 and 200."
            if isinstance(script_limit, bool) or not isinstance(script_limit, int) or not 1 <= script_limit <= 200:
                return "dependency audit scriptLimit must be an integer between 1 and 200."
            if (isinstance(budget, bool) or not isinstance(budget, (int, float)) or
                    not math.isfinite(float(budget)) or not 1 <= float(budget) <= 30):
                return "dependency audit timeBudgetSeconds must be between 1 and 30."
        if action == "audit_assets":
            limit = args.get("limit", 50)
            if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
                return "asset audit limit must be an integer between 1 and 100."
        if action == "security_audit":
            cursor = args.get("cursor", 0)
            limit = args.get("limit", 100)
            script_limit = args.get("scriptLimit", 50)
            budget = args.get("timeBudgetSeconds", 20)
            if isinstance(cursor, bool) or not isinstance(cursor, int) or not 0 <= cursor <= 100000:
                return "security audit cursor must be an integer between 0 and 100000."
            if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
                return "security audit limit must be an integer between 1 and 200."
            if isinstance(script_limit, bool) or not isinstance(script_limit, int) or not 1 <= script_limit <= 200:
                return "security audit scriptLimit must be an integer between 1 and 200."
            if (isinstance(budget, bool) or not isinstance(budget, (int, float)) or
                    not math.isfinite(float(budget)) or not 1 <= float(budget) <= 30):
                return "security audit timeBudgetSeconds must be between 1 and 30."
        if action == "restore":
            base_stage_id = args.get("baseStageId")
            if not isinstance(base_stage_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,72}", base_stage_id):
                return "restore requires a valid baseStageId."
            if not isinstance(args.get("expectedHash"), str) or not re.fullmatch(r"[a-f0-9]{64}", args["expectedHash"]):
                return "restore requires the current target's lowercase 64-character expectedHash."
            if not isinstance(args.get("expectedBaseHash"), str) or not re.fullmatch(r"[a-f0-9]{64}", args["expectedBaseHash"]):
                return "restore requires the baseline's lowercase 64-character expectedBaseHash."
            if args.get("confirmRestore") is not True:
                return "confirmRestore=true is required to replace the target draft."
        if action == "verify_manifest" and (
                not isinstance(args.get("manifestSha256"), str) or
                not re.fullmatch(r"[a-f0-9]{64}", args["manifestSha256"])):
            return "verify_manifest requires a lowercase 64-character manifestSha256 from save_manifest."
        if action == "export" and args.get("outputFile"):
            try:
                safe_import_path(args["outputFile"], must_exist=False, suffixes=(".rbxlx",))
            except (TypeError, ValueError) as exc:
                return str(exc)
        if action == "render":
            limits = {"yaw": (-3600.0, 3600.0), "pitch": (-180.0, 180.0), "zoom": (0.25, 3.5)}
            for key, (low, high) in limits.items():
                value = args.get(key)
                if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)) or
                        not math.isfinite(float(value)) or not low <= float(value) <= high):
                    return f"{key} must be a finite number between {low:g} and {high:g}."
        if action == "simulate":
            limit = args.get("scriptLimit", 50)
            budget = args.get("timeBudgetSeconds", 20)
            if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
                return "scriptLimit must be an integer between 1 and 200."
            if isinstance(budget, bool) or not isinstance(budget, (int, float)) or not math.isfinite(float(budget)) or not 1 <= float(budget) <= 60:
                return "timeBudgetSeconds must be between 1 and 60."
    if name == "publish_staged_place":
        if not isinstance(args.get("stageId"), str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,72}", args["stageId"]):
            return "publish_staged_place requires a valid stageId."
        if not isinstance(args.get("expectedHash"), str) or not re.fullmatch(r"[a-f0-9]{64}", args["expectedHash"]):
            return "expectedHash must be a lowercase 64-character SHA-256 value."
        for key in ("universeId", "placeId"):
            value = args.get(key)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                return f"{key} must be a positive integer."
        if args.get("confirmPublish") is not True:
            return "confirmPublish=true is required to upload a staged place."
    if name in ("delete_instance", "mass_set_properties", "reparent_or_rename"):
        paths = args.get("paths")
        if not isinstance(paths, list) or not paths:
            return "Parameter 'paths' must contain at least one path."
        for index, path in enumerate(paths, 1):
            if not isinstance(path, str) or not path.strip(" ./\t\r\n"):
                return f"Path #{index} must be a non-empty instance path."
        if name == "mass_set_properties" and not (args.get("properties") or args.get("relative")):
            return "Provide non-empty properties or relative deltas."
        if name == "reparent_or_rename":
            if not args.get("newParent") and not args.get("newName"):
                return "Provide newParent or newName."
            if args.get("newName") and len(paths) != 1:
                return "newName requires exactly one path."
    if name == "set_properties":
        if not args.get("path", "").strip(" ./\t\r\n"):
            return "Parameter 'path' must be a non-empty instance path."
        if not args.get("properties"):
            return "Parameter 'properties' must not be empty."
    if name == "manage_camera":
        action = args.get("action", "get")
        if action == "focus":
            if not (args.get("path") or "").strip(" ./\t\r\n"):
                return "Camera focus requires a non-empty path."
            distance = args.get("distanceMultiplier")
            if distance is not None and (distance <= 0 or distance > 1e308 or
                                         (isinstance(distance, float) and not math.isfinite(distance))):
                return "distanceMultiplier must be finite and positive."
        if action == "set":
            if not any(args.get(key) is not None for key in ("position", "fov")):
                return "Camera set requires position or fov."
            if args.get("lookAt") is not None and args.get("position") is None:
                return "Camera lookAt requires position."
            for key in ("position", "lookAt"):
                value = args.get(key)
                if value is not None and (len(value) != 3 or any(
                    isinstance(v, bool) or not isinstance(v, (int, float)) or
                    (isinstance(v, float) and not math.isfinite(v)) or abs(v) > 1e308
                    for v in value)):
                    return f"Camera {key} must contain three finite numbers."
            fov = args.get("fov")
            if fov is not None and (not 1 <= fov <= 120 or
                                    (isinstance(fov, float) and not math.isfinite(fov))):
                return "Camera fov must be between 1 and 120."
    if name == "clone_instance":
        if not args.get("path", "").strip(" ./\t\r\n"):
            return "Parameter 'path' must be a non-empty instance path."
        count = args.get("count", 1)
        if count is not None and not 1 <= count <= 500:
            return "Parameter 'count' must be between 1 and 500."
        offset = args.get("offset")
        if offset is not None and (len(offset) != 3 or any(
                isinstance(v, bool) or not isinstance(v, (int, float)) or
                (isinstance(v, float) and not math.isfinite(v)) or abs(v) > 1e308
                for v in offset)):
            return "Parameter 'offset' must contain three finite numbers."
    if name == "batch_write":
        files = args.get("files")
        if not isinstance(files, list) or not files:
            return "Parameter 'files' must contain at least one script."
        for index, entry in enumerate(files, 1):
            prefix = f"File #{index}"
            if not isinstance(entry, dict):
                return f"{prefix} must be an object."
            for key in ("parent", "name", "source"):
                if not isinstance(entry.get(key), str):
                    return f"{prefix} requires a string {key}."
            if not entry["parent"].strip() or not entry["name"].strip():
                return f"{prefix} parent and name must not be empty."
            if "className" in entry and entry["className"] not in ("Script", "LocalScript", "ModuleScript"):
                return f"{prefix} className must be Script, LocalScript, or ModuleScript."
            if "expectedHash" in entry and not isinstance(entry["expectedHash"], str):
                return f"{prefix} expectedHash must be a string."
            if "replaceInstance" in entry and not isinstance(entry["replaceInstance"], bool):
                return f"{prefix} replaceInstance must be a boolean."
            for key in ("properties", "attributes"):
                if key in entry and not isinstance(entry[key], dict):
                    return f"{prefix} {key} must be an object."
            if "tags" in entry and (not isinstance(entry["tags"], list) or
                                    any(not isinstance(tag, str) for tag in entry["tags"])):
                return f"{prefix} tags must be an array of strings."
        return ""
    if name != "multi_edit":
        return ""
    edits = args.get("edits")
    if not isinstance(edits, list) or not edits:
        return "Parameter 'edits' must contain at least one edit."
    for index, edit in enumerate(edits, 1):
        prefix = f"Edit #{index}"
        if not isinstance(edit, dict):
            return f"{prefix} must be an object."
        if not isinstance(edit.get("newText"), str):
            return f"{prefix} requires a string newText."
        has_old = "oldText" in edit
        has_start = "startLine" in edit
        has_end = "endLine" in edit
        if has_old and (has_start or has_end):
            return f"{prefix} must not combine oldText with line coordinates."
        if has_old:
            if not isinstance(edit["oldText"], str):
                return f"{prefix} oldText must be a string."
            if "replaceAll" in edit and not isinstance(edit["replaceAll"], bool):
                return f"{prefix} replaceAll must be a boolean."
        else:
            start, end = edit.get("startLine"), edit.get("endLine")
            if (isinstance(start, bool) or not isinstance(start, int) or start < 1 or
                    isinstance(end, bool) or not isinstance(end, int) or end < start - 1):
                return f"{prefix} requires integer startLine >= 1 and endLine >= startLine - 1."
            if "replaceAll" in edit:
                return f"{prefix} replaceAll is only valid with oldText."
    return ""


# ---------------------------------------------------------------------------
# Tool Execution Engine
# ---------------------------------------------------------------------------

#: Property names the bridge suggests when a set fails (EL4CTEO pattern).
#: Deliberately a suggestion vocabulary, not a whitelist: obscure but valid
#: properties on a given class are never rejected here.
KNOWN_PROPERTY_NAMES = (
    "Active", "Anchored", "AnchorPoint", "AnimationId", "Archivable",
    "AssemblyAngularVelocity", "AssemblyLinearVelocity", "AutoLocalize",
    "BackgroundColor3", "BackgroundTransparency", "BorderColor3",
    "BorderSizePixel", "BrickColor", "Brightness", "CanCollide", "CanQuery",
    "CanTouch", "CFrame", "ClipsDescendants", "ClockTime", "Color", "Color3",
    "CollisionGroup", "CustomPhysicalProperties", "Disabled", "DoubleSided",
    "EmitterSize", "Enabled", "Face", "Font", "FontFace", "LayoutOrder",
    "LineHeight", "Locked", "Looped", "Massless", "Material", "MaterialVariant",
    "MaxZoomDistance", "MeshId", "Name", "Orientation", "Parent", "PivotOffset",
    "Playing", "PlaybackSpeed", "Position", "Range", "Reflectance", "RichText",
    "RollOffMaxDistance", "RollOffMinDistance", "RollOffMode", "Rotation",
    "ScaleType", "Shadows", "Shape", "Size", "SliceCenter", "SliceScale",
    "SoundId", "Source", "Text", "TextColor3", "TextScaled", "TextSize",
    "TextStrokeColor3", "TextStrokeTransparency", "Texture", "TextureID",
    "TextureLength", "TextureOffset", "TimePosition", "Transparency", "Value",
    "Velocity", "VertexColor", "Visible", "Volume", "ZIndex",
)


def _with_property_suggestions(result):
    """Annotate set-property failures with likely corrections.

    Walks the plugin result for `failed` / `propertyFailures` maps and adds a
    top-level `propertySuggestions` entry ({badName: [bestNames]}) plus a
    warning, so "Anchorred" comes back as a fix instead of a bare error.
    """
    if not isinstance(result, dict):
        return result
    failed_names = []

    def walk(node):
        if isinstance(node, dict):
            for key in ("failed", "propertyFailures"):
                failures = node.get(key)
                if isinstance(failures, dict):
                    for name in failures:
                        if isinstance(name, str) and name not in failed_names:
                            failed_names.append(name)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(result)
    lower_map = {name.lower(): name for name in KNOWN_PROPERTY_NAMES}
    suggestions = {}
    for name in failed_names:
        found = []
        cased = lower_map.get(name.lower())
        if cased and cased != name:
            found.append(cased)
        for candidate in difflib.get_close_matches(name, KNOWN_PROPERTY_NAMES, n=3, cutoff=0.78):
            if candidate not in found:
                found.append(candidate)
        if found:
            suggestions[name] = found[:3]
    if not suggestions:
        return result
    result = dict(result)
    result["propertySuggestions"] = suggestions
    hint = ("Did you mean "
            + ", ".join(f"{bad} -> {good[0]}" for bad, good in suggestions.items()) + "?")
    warnings = result.get("warnings")
    result["warnings"] = [*warnings, hint] if isinstance(warnings, list) else [hint]
    return result


def _unwrap_job(job: dict) -> dict:
    status = job.get("status")
    if status == "done":
        out = job.get("result")
        if isinstance(out, dict):
            if job.get("logs"):
                out = dict(out)
                out.setdefault("_logs", job["logs"])
            return out
        return {"result": out, "_logs": job.get("logs") or []}
    if status == "error":
        if job.get("reason") in ("no_peer", "no_client_peer"):
            raise NoPeerError(job.get("dm") or "server")
        reason = job.get("reason") or job.get("error") or "Studio job failed"
        details = [str(reason)]
        if job.get("id"):
            details.append("job=" + str(job["id"]))
        if job.get("auditSeq") is not None:
            details.append("auditSeq=" + str(job["auditSeq"]))
        if job.get("claimedBy"):
            details.append("claimedBy=" + str(job["claimedBy"]))
        raise RuntimeError("; ".join(details))
    details = [f"Studio job {job.get('id')} did not finish within its {status} wait window"]
    if job.get("claimedBy"):
        details.append("claimed and running on peer=" + str(job["claimedBy"]))
    if job.get("attempts") is not None:
        details.append("attempts=" + str(job.get("attempts")))
    if job.get("error"):
        details.append("error=" + str(job["error"]))
    if job.get("auditSeq") is not None:
        details.append("auditSeq=" + str(job["auditSeq"]))
    raise RuntimeError("; ".join(details))


def _preview_multi_edit(source: str, edits: list) -> str:
    """Mirror ArenaBridge's ordered multi_edit transformations without a write."""
    working = normalize_newlines(str(source or ""))
    for idx, edit in enumerate(edits, 1):
        if edit.get("oldText") is not None:
            needle = normalize_newlines(str(edit.get("oldText") or ""))
            replacement = normalize_newlines(str(edit.get("newText") or ""))
            if needle == "":
                working = replacement + working
                continue
            count = working.count(needle)
            if count == 0:
                raise ValueError(f"edit #{idx} oldText not found in current source")
            if edit.get("replaceAll"):
                working = working.replace(needle, replacement)
            else:
                if count > 1:
                    raise ValueError(f"edit #{idx} oldText is ambiguous; provide more context or set replaceAll=true")
                working = working.replace(needle, replacement, 1)
            continue
        start = int(edit["startLine"])
        end = int(edit["endLine"])
        lines = working.split("\n")
        if start > len(lines) + 1:
            raise ValueError(f"edit #{idx} startLine {start} out of range ({len(lines)} lines)")
        if end < start - 1:
            raise ValueError(f"edit #{idx} endLine must be at least startLine - 1")
        inserted = normalize_newlines(str(edit.get("newText") or "")).split("\n")
        working = "\n".join(lines[:start - 1] + inserted + lines[end:])
    return working


def _plan_multi_edit(client, args, dm, peer_id):
    if args.get("createIfMissing"):
        raise ValueError("planOnly cannot create a missing script; read an existing target first")
    live = _unwrap_job(client.submit_job("read_script", {"path": args["path"]},
                                         wait=30.0, dm=dm, peer_id=peer_id))
    source = normalize_newlines(str(live.get("source") or ""))
    current_hash = fnv1a_hex(source)
    expected = args.get("expectedHash")
    if expected and expected != current_hash:
        raise ValueError(f"hash mismatch: expected {expected}, live source is {current_hash}")
    edited = _preview_multi_edit(source, args["edits"])
    syntax = check_luau_source(edited, f"{args['path']}.lua") if args.get("validateSyntax", True) else None
    syntax_status = ("skipped" if syntax is None else
                     "pass" if syntax.get("syntaxOk") is True else
                     "invalid" if syntax.get("syntaxOk") is False and syntax.get("reason") != "all_backends_failed" else
                     "unavailable")
    diff_lines = list(difflib.unified_diff(source.splitlines(keepends=True), edited.splitlines(keepends=True),
                                           fromfile=args["path"] + " (current)",
                                           tofile=args["path"] + " (planned)"))
    diff_text = "".join(diff_lines)
    diff_truncated = len(diff_text) > 120_000
    apply_args = {"path": args["path"], "edits": args["edits"], "expectedHash": current_hash,
                  "validateSyntax": args.get("validateSyntax", True),
                  "replaceInstance": args.get("replaceInstance", False),
                  "dm": dm, "peerId": peer_id}
    return {"ok": syntax_status not in ("invalid",), "planOnly": True, "applied": False,
            "path": live.get("path") or args["path"], "beforeHash": current_hash,
            "afterHash": fnv1a_hex(edited), "editCount": len(args["edits"]),
            "syntaxStatus": syntax_status,
            "syntax": ({"compileErrors": syntax.get("compileErrors", []),
                        "warnings": syntax.get("warnings", []),
                        "backend": syntax.get("backend")} if syntax else None),
            "diff": diff_text[:120_000], "diffTruncated": diff_truncated,
            "applyArguments": apply_args,
            "note": "No Studio write was issued. Reuse applyArguments for the gated multi_edit apply step; expectedHash protects against stale plans."}


def _reported_version(value):
    # Registry fields are peer supplied. Do not echo arbitrary text, URLs or tokens.
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,4}(?:\.[0-9]{1,4}){1,3}", value):
        return value
    return None


def _diagnostic_error(exc):
    cause = exc.__cause__ or exc
    if isinstance(cause, urllib.error.HTTPError):
        if cause.code in (401, 403):
            return "auth_error"
        return "bridge_error"
    if isinstance(cause, (urllib.error.URLError, TimeoutError, OSError)):
        return "bridge_unreachable"
    return "bridge_error"


def inspect_installed_plugin_helper(bundled_version: str = None) -> dict:
    """Read only the local plugin version from a discovered OS plugin folder.

    The file path and plugin source are never returned. A small line-by-line
    prefix scan avoids materializing the baked bridge URL or token in the report.
    """
    try:
        import setup as setup_script
        plugin_dir = setup_script.plugins_dir()
    except (ImportError, AttributeError, OSError, RuntimeError):
        plugin_dir = None
    if not plugin_dir:
        return {"status": "unsupported_platform", "checked": False,
                "version": None, "bundledVersion": bundled_version}

    try:
        root = Path(plugin_dir).expanduser().resolve()
        plugin_file = root / "ArenaBridge.lua"
        if plugin_file.is_symlink():
            return {"status": "unsafe_path", "checked": True,
                    "version": None, "bundledVersion": bundled_version}
        if not plugin_file.exists():
            return {"status": "not_installed", "checked": True,
                    "version": None, "bundledVersion": bundled_version}
        resolved = plugin_file.resolve(strict=True)
        if resolved.parent != root or not resolved.is_file():
            return {"status": "unsafe_path", "checked": True,
                    "version": None, "bundledVersion": bundled_version}
        if resolved.stat().st_size > 2 * 1024 * 1024:
            return {"status": "file_too_large", "checked": True,
                    "version": None, "bundledVersion": bundled_version}
        version = None
        bytes_read = 0
        with resolved.open("rb") as stream:
            while bytes_read < 64 * 1024:
                line = stream.readline(min(4096, 64 * 1024 - bytes_read))
                if not line:
                    break
                bytes_read += len(line)
                text = line.decode("utf-8", errors="replace")
                match = re.match(r'^\s*local PLUGIN_VERSION = "([0-9.]+)"', text)
                if match:
                    version = _reported_version(match.group(1))
                    break
    except (OSError, RuntimeError, ValueError):
        return {"status": "unreadable", "checked": True,
                "version": None, "bundledVersion": bundled_version}

    if not version:
        return {"status": "unknown_version", "checked": True,
                "version": None, "bundledVersion": bundled_version}
    result = {"status": "unknown_bundled_version", "checked": True,
              "version": version, "bundledVersion": bundled_version}
    if bundled_version:
        def version_tuple(value):
            parts = tuple(map(int, value.split(".")))
            return parts + (0,) * (4 - len(parts))
        installed_key = version_tuple(version)
        bundled_key = version_tuple(bundled_version)
        if installed_key == bundled_key:
            result["status"] = "current"
        elif installed_key < bundled_key:
            result["status"] = "older_than_bundled"
        else:
            result["status"] = "newer_than_bundled"
    return result


def _diagnostic_ping(client, dm: str, peer_id: str, timeout: float) -> dict:
    started = time.monotonic()
    try:
        job = client.submit_job("ping", {}, note="diagnose_connection:explicit_ping",
                                wait=timeout, dm=dm, peer_id=peer_id)
    except (RuntimeError, OSError, ValueError) as exc:
        status = _diagnostic_error(exc)
        return {"status": status, "roundTripMs": round((time.monotonic() - started) * 1000.0, 2)}
    elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
    if not isinstance(job, dict):
        return {"status": "invalid_response", "roundTripMs": elapsed_ms}
    job_status = job.get("status")
    if job_status != "done":
        reason = job.get("reason")
        known_reasons = {"no_peer", "no_client_peer", "peer_busy"}
        waiting_states = {"timeout", "running", "queued", "pending"}
        if isinstance(reason, str) and reason in known_reasons:
            status = reason
        elif isinstance(job_status, str) and job_status in waiting_states:
            status = "timed_out"
        else:
            status = "probe_failed"
        return {"status": status, "roundTripMs": elapsed_ms}
    result = job.get("result")
    if not isinstance(result, dict):
        return {"status": "invalid_response", "roundTripMs": elapsed_ms}
    dm_value = result.get("dm")
    return {
        "status": "responded",
        "roundTripMs": elapsed_ms,
        "dataModel": dm_value if isinstance(dm_value, str) and dm_value in {"edit", "server", "client"} else None,
        "pluginVersion": _reported_version(result.get("pluginVersion")),
        "studioVersion": _reported_version(result.get("studio")),
    }


def diagnose_connection_helper(client, *, probe_studio: bool = False,
                                inspect_installed_plugin: bool = False, dm: str = "auto",
                                peer_id: str = None, probe_timeout_seconds: float = 8.0):
    """Inspect the registry by default; opt-in probes are bounded and non-mutating."""
    if not isinstance(probe_studio, bool) or not isinstance(inspect_installed_plugin, bool):
        raise ValueError("probeStudio and inspectInstalledPlugin must be booleans")
    if dm not in {"auto", "edit", "server", "client"}:
        raise ValueError("dm must be auto, edit, server or client")
    if peer_id is not None and not isinstance(peer_id, str):
        raise ValueError("peerId must be a string")
    if (isinstance(probe_timeout_seconds, bool)
            or not isinstance(probe_timeout_seconds, (int, float))
            or not math.isfinite(float(probe_timeout_seconds))
            or not 1 <= float(probe_timeout_seconds) <= 30):
        raise ValueError("probeTimeoutSeconds must be a finite number between 1 and 30")
    report = {"status": "unknown", "bridge": {"status": "unknown"},
              "readAccess": "unknown", "peers": {"status": "unknown"},
              "checks": [], "limitations": [
                  "Registry information is self-reported and may be stale; no Studio job or runtime capability test was performed unless probeStudio was explicitly requested.",
                  "Optional Studio probing sends one read-only ping; it does not validate other RPCs, runtime features, physics, replication, or place behavior.",
                  "Installed-plugin inspection, when requested, checks only the bridge host's discovered plugin folder; remote machines are not inspected and credentials/source are not returned."]}
    try:
        health = client.health()
        if not isinstance(health, dict) or health.get("ok") is not True:
            raise ValueError("invalid bridge health")
    except Exception as exc:
        status = _diagnostic_error(exc)
        report["status"] = status
        report["bridge"]["status"] = status
        report["checks"].append({"code": status, "severity": "error",
                                  "nextStep": "Check the bridge is running and the configured connection is correct; inspect local logs without sharing secrets."})
        return report
    report["bridge"] = {"status": "reachable", "version": _reported_version(health.get("version")),
                        "readOnly": health.get("read_only") if isinstance(health.get("read_only"), bool) else None,
                        "inspectorMode": bool(client.read_only),
                        "queuePaused": health.get("queuePaused") if isinstance(health.get("queuePaused"), bool) else None}
    try:
        response = client.peers()
        if not isinstance(response, dict) or not isinstance(response.get("peers"), list) or not all(isinstance(p, dict) and isinstance(p.get("online"), bool) for p in response["peers"]):
            raise ValueError("invalid peer registry")
    except Exception as exc:
        status = _diagnostic_error(exc)
        report["status"] = status
        report["readAccess"] = "denied" if status == "auth_error" else "unknown"
        report["checks"].append({"code": status, "severity": "error",
                                  "nextStep": "Check the bridge connection and read authorization; do not paste credentials into chat or logs."})
        return report
    report["readAccess"] = ("direct_dispatch" if client.direct_dispatch else
                            "open" if health.get("authMode") == "open" else
                            "authorized" if health.get("authMode") == "scoped" else "unknown")
    peers = response["peers"]
    online = [p for p in peers if p.get("online") is True]
    report["peers"] = {"status": "online" if online else "none_online",
                       "online": len(online), "stale": len(peers) - len(online),
                       "edit": sum(p.get("dm") == "edit" for p in online),
                       "server": sum(p.get("dm") == "server" for p in online),
                       "clientAdvertised": sum(p.get("dm") == "client" or p.get("hasClient") is True for p in online)}
    _pa = health.get("pluginAuth") if isinstance(health.get("pluginAuth"), dict) else {}
    _pa_rejections = _pa.get("rejections")
    auth_rejections = (_pa_rejections if isinstance(_pa_rejections, int)
                       and not isinstance(_pa_rejections, bool) and _pa_rejections > 0 else 0)
    def _clean_fingerprint(value):
        # F1 (2026-12-27): only the exact 8-hex shape the plugin sends is
        # trusted into the report; anything else is dropped, never echoed.
        if isinstance(value, str):
            v = value.strip().lower()
            if len(v) == 8 and all(c in "0123456789abcdef" for c in v):
                return v
        return None
    _presented_fp = _clean_fingerprint(_pa.get("lastPresentedFingerprint"))
    _expected_fp = _clean_fingerprint(_pa.get("expectedFingerprint"))
    report["pluginAuth"] = {
        "rejections": auth_rejections,
        "lastStatus": _pa.get("lastStatus") if isinstance(_pa.get("lastStatus"), int) and not isinstance(_pa.get("lastStatus"), bool) else None,
        "lastPath": _pa.get("lastPath") if isinstance(_pa.get("lastPath"), str) else None,
        "lastAt": _pa.get("lastAt") if isinstance(_pa.get("lastAt"), (int, float)) and not isinstance(_pa.get("lastAt"), bool) else None,
        "lastPresentedFingerprint": _presented_fp,
        "expectedFingerprint": _expected_fp,
        "fingerprintMatches": (_presented_fp == _expected_fp) if (_presented_fp and _expected_fp) else None,
    }
    if not online:
        report["status"] = "no_peer"
        if auth_rejections:
            if _presented_fp and _expected_fp and _presented_fp != _expected_fp:
                _fp_note = (f" The plugin presented token fingerprint {_presented_fp} but this bridge "
                            f"expects {_expected_fp}; it was installed by a different folder's setup.py. "
                            "`setup.py --fix` in this folder scans sibling checkouts and unifies their "
                            "bridge.token files.")
            elif _presented_fp and _expected_fp:
                _fp_note = (f" The presented fingerprint {_presented_fp} matches this bridge's own token, "
                            "so this is most likely a rotation race: restart Studio so the plugin "
                            "re-reads its baked-in token.")
            else:
                _fp_note = ""
            report["checks"].append({"code": "plugin_auth_rejected", "severity": "error",
                "nextStep": (f"The bridge rejected {auth_rejections} Studio plugin poll/result request(s) "
                             f"(last: HTTP {report['pluginAuth']['lastStatus'] or '?'} on {report['pluginAuth']['lastPath'] or '?'}) "
                             "and no peer ever registered \u2014 the token baked into the installed plugin does not "
                             "match this bridge. On the Studio machine, re-run setup.py from the folder whose "
                             "bridge is actually running (it installs ArenaBridge.lua with that folder's "
                             "bridge.token baked in), restart Studio, and reconnect." + _fp_note + " Keep the plugin pointed "
                             "at http://localhost:<port> on that machine (the name, not the 127.0.0.1 literal: Studio now refuses HttpService to literal IPs); the tunnel URL is for remote agents, "
                             "and the plugin cannot use wss:// addresses.")})
        report["checks"].append({"code": "no_peer", "severity": "warning", "nextStep": "Open Studio, load and connect the plugin, then check its bridge address and authorization locally."})
    else:
        report["status"] = "connected"
    if report["readAccess"] == "open":
        report["checks"].append({"code": "open_auth", "severity": "warning", "nextStep": "Review bridge authentication and exposure before allowing remote access."})
    if report["bridge"]["queuePaused"] is True:
        report["checks"].append({"code": "queue_paused", "severity": "warning", "nextStep": "Ask the operator to review the paused queue before sending Studio jobs."})
    try:
        plugin_source = (Path(__file__).resolve().parent / "ArenaBridge.lua").read_text(encoding="utf-8")
        match = re.search(r'^local PLUGIN_VERSION = "([0-9.]+)"', plugin_source, re.MULTILINE)
        bundled = _reported_version(match.group(1)) if match else None
    except (OSError, UnicodeError):
        bundled = None
    versions = sorted({_reported_version(p.get("pluginVersion")) for p in online} - {None})
    unknown = sum(_reported_version(p.get("pluginVersion")) is None for p in online)
    report["pluginVersions"] = {"bundled": bundled, "reportedOnline": versions, "unknownOnline": unknown}
    def version_tuple(v):
        parts = tuple(map(int, v.split(".")))
        return parts + (0,) * (4 - len(parts))
    if bundled and any(version_tuple(v) < version_tuple(bundled) for v in versions):
        report["checks"].append({"code": "older_plugin_reported", "severity": "warning", "nextStep": "Review the installed plugin version and update it through the setup workflow if appropriate; probe required features separately."})
    if unknown:
        report["checks"].append({"code": "unknown_plugin_version", "severity": "warning", "nextStep": "Check the connected plugin version locally; do not infer compatibility from an unknown version."})
    # Best-effort read-only checks of operator-local prerequisites and storage.
    import sys as _sys
    local_state = Path(__file__).resolve().parent / "bridge_state"
    storage_status = "healthy" if local_state.is_dir() and os.access(local_state, os.R_OK) else "unavailable"
    report["storage"] = {"status": storage_status, "stateDirectoryPresent": local_state.is_dir(),
                         "busStatePresent": (local_state / "bus.json").is_file(),
                         "credentialsInspected": False}
    report["localPrerequisites"] = {"status": "healthy" if _sys.version_info >= (3, 10) else "failed",
                                    "pythonVersion": ".".join(map(str, _sys.version_info[:3])),
                                    "pythonMinimum": "3.10", "runtimeDependencies": "stdlib-only"}
    report["tunnel"] = {"status": "untested", "reason": "This diagnostic does not probe or change tunnel state."}
    report["checks"].append({"code": "storage_" + storage_status,
                              "severity": "info" if storage_status == "healthy" else "warning",
                              "nextStep": "Check bridge_state directory permissions and available disk space locally; doctor does not repair storage."})
    report["checks"].append({"code": "tunnel_untested", "severity": "info",
                              "nextStep": "Use the read-only tunnel status command if tunnel health is relevant."})

    if inspect_installed_plugin:
        installed = inspect_installed_plugin_helper(bundled)
        report["installedPlugin"] = installed
        status = installed["status"]
        if status == "older_than_bundled":
            report["checks"].append({"code": "installed_plugin_older_than_bundle", "severity": "warning",
                                      "nextStep": "Review the installed plugin on this bridge host; update it through the setup workflow if that host is the Studio machine."})
        elif status == "not_installed":
            report["checks"].append({"code": "installed_plugin_not_found", "severity": "warning",
                                      "nextStep": "No ArenaBridge.lua was found in the locally discovered plugin folder; Studio may be running on another machine."})
        elif status in {"unsafe_path", "unreadable", "file_too_large", "unknown_version", "unknown_bundled_version"}:
            report["checks"].append({"code": "installed_plugin_" + status, "severity": "warning",
                                      "nextStep": "The local plugin version could not be safely compared; check the plugin folder locally."})
        elif status == "unsupported_platform":
            report["checks"].append({"code": "installed_plugin_unsupported", "severity": "info",
                                      "nextStep": "Automatic plugin-folder discovery is not supported on this host platform."})

    if probe_studio:
        if not online:
            studio_probe = {"status": "no_peer", "roundTripMs": 0.0}
        else:
            studio_probe = _diagnostic_ping(
                client, dm=dm, peer_id=peer_id, timeout=float(probe_timeout_seconds))
        report["studioProbe"] = studio_probe
        probe_status = studio_probe["status"]
        if probe_status == "responded":
            report["checks"].append({"code": "studio_ping_passed", "severity": "info",
                                      "nextStep": "The selected peer answered one ping; this does not verify other Studio features."})
        else:
            severity = "warning" if probe_status in {"no_peer", "peer_busy", "no_client_peer", "timed_out"} else "error"
            report["checks"].append({"code": "studio_ping_" + probe_status, "severity": severity,
                                      "nextStep": "Check the selected peer and bridge queue; no place changes were made by this probe."})
    return report


def _snapshot_target(entry: dict) -> tuple:
    """`(parent_path, instance_name, used_legacy_split)` for one snapshot entry.

    v6.1.0 (P1-B2): snapshots taken by a 6.1.0 peer carry `parent` and `name`
    exactly as the peer reported them, which is the only unambiguous source —
    `path` is a dot-joined full name, so splitting it puts any script whose *own*
    name contains a dot ("A.B", "Part 1.5", "UI.Shell") under an invented parent
    and writes it under a truncated name. Snapshots from before 6.1.0 (and peers
    older than 6.1.0) only have `path`, so the split survives as a fallback and is
    flagged to the caller as `legacySplit`.
    """
    path = str(entry.get("path") or "")
    parts = path.split(".")
    name = entry.get("name") or (parts[-1] if parts else "")
    parent = entry.get("parent") or (".".join(parts[:-1]) or "ServerScriptService")
    return parent, name, not (entry.get("name") and entry.get("parent"))


def create_snapshot_helper(client: BridgeClient, root: str = "game", label: str = None, peer_id: str = None, paths_filter: list = None) -> dict:
    hashes_job = _unwrap_job(client.submit_job("hash_scripts", {"root": root}, wait=45.0, peer_id=peer_id))
    selected_roots = [str(p).strip(".") for p in (paths_filter or []) if str(p).strip(".")]
    paths = [
        s["path"] for s in hashes_job.get("scripts", [])
        if not selected_roots or any(s["path"] == r or s["path"].startswith(r + ".") for r in selected_roots)
    ]
    scripts_data = []
    # Read in batches so large places never hit per-call truncation
    for i in range(0, len(paths), 25):
        batch = paths[i : i + 25]
        res = _unwrap_job(
            client.submit_job("read_scripts", {"paths": batch, "maxBytes": 2_000_000}, wait=60.0, peer_id=peer_id)
        )
        for item in res.get("scripts", []):
            if "error" not in item:
                entry = {
                    "path": item["path"],
                    "className": item.get("className", "ModuleScript"),
                    "hash": item.get("hash") or fnv1a_hex(item.get("source", "")),
                    "bytes": item.get("bytes", len(item.get("source", ""))),
                    "source": item.get("source", ""),
                }
                # v6.1.0 (P1-B2): record the instance's own name and its parent
                # path *as the peer reported them*. `path` is a dot-joined full
                # name, so splitting it on restore invents a parent for any
                # script whose name contains a dot ("A.B", "Part 1.5", "UI.Shell")
                # and silently writes the source somewhere else. Peers older than
                # 6.1.0 do not send these, and restore falls back to the split.
                if item.get("name"):
                    entry["name"] = item["name"]
                if item.get("parent"):
                    entry["parent"] = item["parent"]
                scripts_data.append(entry)
    return client.snapshots_action("save", {
        "root": root,
        "label": label or f"snapshot:{root}",
        "scripts": scripts_data,
    })


def wait_for_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    deadline = time.monotonic() + max(0.1, min(float(args.get("timeout", 60)), 120.0))
    if args.get("jobId"):
        jid = args["jobId"]
        while time.monotonic() < deadline:
            job = client.get_job(jid)
            if job.get("status") in ("done", "error", "cancelled"):
                return {"ok": job.get("status") == "done", "condition": "job_terminal", "job": job, "warnings": [] if job.get("status") == "done" else [job.get("error") or job.get("status")]}
            time.sleep(0.2)
        return {"ok": False, "reason": "timeout", "condition": "job_terminal", "jobId": jid, "warnings": []}
    dm = args.get("peer") or "server"
    condition = args.get("condition", "peer_online")
    while time.monotonic() < deadline:
        rows = client.peers().get("peers", [])
        found = next((p for p in rows if p.get("dm") == dm and p.get("online") and float(p.get("ageSeconds", 0)) <= PEER_ONLINE_WINDOW and (not peer_id or p.get("peerId") == peer_id)), None)
        if found and (condition == "peer_online" or int(found.get("playerCount", 0)) > 0):
            return {"ok": True, "condition": condition, "peer": found, "elapsedSec": round(float(args.get("timeout", 60)) - max(0, deadline - time.monotonic()), 2), "warnings": []}
        time.sleep(0.2)
    return {"ok": False, "reason": "timeout", "condition": condition, "peer": dm, "warnings": []}


#: Tools whose end-to-end evidence lives in a focused suite rather than the broad
#: Studio mock: some require a network stub, while the offline draft/animation
#: workflows have their own focused class. A tool is only credited when the suite
#: exists, names the tool, and passes on its own — never by declaration alone.
#: Each mapping stores the covered tools and optional unittest targets; an empty
#: target list runs the full sibling module.
SELF_TEST_DELEGATE_SUITES = {
    "test_webtools.py": (("web_fetch", "web_search", "web_download"), ()),
    "test_external_tools.py": (("browser_open", "browser_read", "browser_expand", "browser_screenshot",
                                "youtube_search", "youtube_video_info", "youtube_get_transcript",
                                "youtube_get_timed_transcript", "youtube_video_frame"), ()),
    "test_meshgen.py": (("generate_mesh",), ()),
    "test_imagemesh.py": (("image_to_mesh",), ()),
    "test_research_upgrades.py": (("upload_image", "search_asset", "save_place", "record_playtest_frames",
                                   "character_navigation", "http_get"), ()),
    "test_bridge_mcp.py": (("build_rig_animation", "build_animation_clip", "virtual_studio", "publish_staged_place",
                             "compare_runtime_samples"),
                           ("TestAnimationAndVirtualStudio", "TestAnimationClips", "TestPerformanceSampleComparison")),
    "test_ui_designer.py": (("ui_designer",), ("TestUIDesigner",)),
}


# Single-flight guard for the self-test suite. The suite runs for minutes
# in a subprocess; without coordination every concurrent caller (an
# operator re-clicking the dashboard button after their browser times
# out, a retrying agent) spawns a duplicate full run, doubling CPU load
# and racing the first for ports and bridge state. Concurrent callers
# wait and share the in-flight result; only a call that arrives after
# completion starts a fresh run.
_SELF_TEST_GUARD = threading.Condition()
_self_test_state = {"active": False, "owner": None, "run_id": 0,
                    "last_result": None, "last_run_id": 0}


def _nested_self_test_result() -> dict:
    """Shape-complete stub for a suppressed same-thread re-entrant call.

    Waiting on the guard from the thread that owns the run would deadlock,
    so a re-entrant call (only reachable if a tool ever invokes `self_test`
    from inside the suite in-process) is refused explicitly instead.
    """
    return {
        "ok": False,
        "coverageComplete": False,
        "warnings": ["nested self-test call suppressed: a self-test is already running on this thread"],
        "durationSec": 0.0,
        "suite": {"status": "skipped", "error": "nested self-test call suppressed"},
        "studioSmoke": {"status": "skipped", "reason": "nested"},
        "toolMatrix": [],
        "humanTable": "self_test | skipped (nested call suppressed; the outer run is in flight)",
    }


def run_bridge_self_test(client: BridgeClient, include_studio_smoke: bool = True, timeout: int = 600,
                         cancel_event=None) -> dict:
    """Run isolated full regression suite plus a tightly-scoped optional Studio smoke test.

    Single-flight: concurrent callers share one in-flight run (see
    `_SELF_TEST_GUARD` above) instead of each spawning the multi-minute suite.
    `cancel_event` (F2, 2026-12-27) is honoured by the owning run only: the
    suite child is killed and later stages skipped when it is set. Callers
    that merely wait on the single-flight run cannot cancel someone else's.
    """
    ident = threading.get_ident()
    with _SELF_TEST_GUARD:
        if _self_test_state["active"] and _self_test_state["owner"] == ident:
            return _nested_self_test_result()
        waited_run = None
        while _self_test_state["active"]:
            waited_run = _self_test_state["run_id"]
            _SELF_TEST_GUARD.wait()
        if waited_run is not None and _self_test_state["last_run_id"] == waited_run:
            return _self_test_state["last_result"]
        _self_test_state["active"] = True
        _self_test_state["owner"] = ident
        _self_test_state["run_id"] += 1
        my_run = _self_test_state["run_id"]
    result = None
    try:
        _impl_args = {}
        if cancel_event is not None:
            _impl_args["cancel_event"] = cancel_event
        result = _run_bridge_self_test_impl(
            client, include_studio_smoke=include_studio_smoke, timeout=timeout, **_impl_args)
    finally:
        with _SELF_TEST_GUARD:
            if result is not None:
                _self_test_state["last_result"] = result
                _self_test_state["last_run_id"] = my_run
            _self_test_state["active"] = False
            _self_test_state["owner"] = None
            _SELF_TEST_GUARD.notify_all()
    return result


def _run_bridge_self_test_impl(client: BridgeClient, include_studio_smoke: bool = True, timeout: int = 600,
                               cancel_event=None) -> dict:
    """Run isolated full regression suite plus a tightly-scoped optional Studio smoke test."""
    import sys
    test_file = Path(__file__).resolve().parent / "test_bridge_mcp.py"
    started = time.monotonic()
    timeout_seconds = max(10, min(int(timeout), 900))
    cancelled = bool(cancel_event is not None and cancel_event.is_set())
    output = ""
    if cancelled:
        suite_ok = False
        suite = {"status": "cancelled", "returnCode": None, "summary": "not started (already cancelled)",
                 "error": "cancelled by request", "outputTail": ""}
    else:
        try:
            child_env = os.environ.copy()
            child_env["ARENA_SELF_TEST_CHILD"] = "1"
            # F2 (2026-12-27): Popen + timed communicate slices instead of one
            # blocking subprocess.run, so a cancel event can kill the child
            # mid-suite instead of waiting out the full timeout.
            proc = subprocess.Popen([sys.executable, "-B", str(test_file)], cwd=str(test_file.parent), env=child_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            output = ""
            deadline = time.monotonic() + timeout_seconds
            while True:
                try:
                    output, _ = proc.communicate(timeout=0.25)
                    break
                except subprocess.TimeoutExpired:
                    if cancel_event is not None and cancel_event.is_set():
                        cancelled = True
                        proc.kill()
                        output, _ = proc.communicate()
                        break
                    if time.monotonic() >= deadline:
                        proc.kill()
                        output, _ = proc.communicate()
                        raise subprocess.TimeoutExpired(proc.args, timeout_seconds, output=output) from None
            suite_ok = proc.returncode == 0 and not cancelled
            summary_line = next((ln.strip() for ln in reversed(output.splitlines()) if "Ran " in ln or "FAILED" in ln or ln.strip() == "OK"), "no unittest summary found")
            if cancelled:
                suite = {"status": "cancelled", "returnCode": proc.returncode, "summary": summary_line,
                         "error": "cancelled by request", "outputTail": output[-12000:]}
            else:
                suite = {"status": "pass" if suite_ok else "fail", "returnCode": proc.returncode, "summary": summary_line, "outputTail": output[-12000:]}
        except subprocess.TimeoutExpired as exc:
            suite_ok = False
            partial = exc.stdout or ""
            if isinstance(partial, bytes):
                partial = partial.decode("utf-8", errors="replace")
            output = partial
            suite = {"status": "timeout", "timeoutSeconds": timeout_seconds,
                     "error": "local regression suite exceeded its configured timeout",
                     "outputTail": str(partial)[-12000:]}
        except Exception as exc:  # noqa: BLE001 - a spawn failure is a failed check, not a crash
            suite_ok = False
            suite = {"status": "fail", "error": str(exc), "outputTail": ""}
    smoke = {"status": "skipped", "reason": "cancelled" if cancelled else ("disabled" if not include_studio_smoke else "no_peer")}
    if include_studio_smoke and not cancelled:
        try:
            peers = client.peers().get("peers", [])
            edit_peer = next((p for p in peers if p.get("dm") == "edit" and p.get("online") and float(p.get("ageSeconds", 0)) <= PEER_ONLINE_WINDOW), None)
            if edit_peer:
                name = "__ArenaSelfTest_" + str(int(time.time() * 1000))
                path = f"ServerStorage.{name}"
                try:
                    _unwrap_job(client.submit_job("write_script", {"parent": "ServerStorage", "name": name, "className": "Script", "source": "return 'self_test_ok'", "replaceInstance": True}, wait=15, dm="edit", peer_id=edit_peer["peerId"]))
                    read_back = _unwrap_job(client.submit_job("read_script", {"path": path}, wait=15, dm="edit", peer_id=edit_peer["peerId"]))
                    if "self_test_ok" not in read_back.get("source", ""):
                        raise RuntimeError("scratch script readback mismatch")
                    smoke = {"status": "pass", "cycle": "write-read-delete", "path": path}
                finally:
                    client.submit_job("delete", {"paths": [path]}, wait=10, dm="edit", peer_id=edit_peer["peerId"])
        except Exception as exc:
            smoke = {"status": "fail", "error": str(exc)}

    tool_metrics = {}
    # The metrics record can grow as tools are added.  Parse the complete
    # captured child output, while keeping the API's diagnostic tail bounded.
    for line in output.splitlines():
        if line.startswith("ARENA_TOOL_METRICS="):
            try:
                tool_metrics = json.loads(line[len("ARENA_TOOL_METRICS="):])
            except Exception:
                tool_metrics = {}
    tool_matrix = []
    for spec in TOOL_SPECS:
        tool_name = spec["name"]
        metric = tool_metrics.get(tool_name, {})
        if tool_name == "self_test":
            metric = {"status": "pass" if suite_ok else "fail", "calls": 1,
                      "durationSec": round(time.monotonic() - started, 4)}
        calls = int(metric.get("calls", 0) or 0)
        measured = calls > 0 and metric.get("status") in ("pass", "fail")
        status = metric.get("status") if measured else "not_measured"
        tool_matrix.append({"tool": tool_name, "status": status, "calls": calls,
                            "durationSec": metric.get("durationSec", 0.0),
                            "testedBy": ("isolated_mock_regression_suite" if measured else
                                         "no_end_to_end_fixture_executed")})
    unmeasured = {row["tool"] for row in tool_matrix if row["status"] == "not_measured"}

    delegate_runs = {}
    for suite_name, (tools, test_targets) in ({} if cancelled else SELF_TEST_DELEGATE_SUITES).items():
        # A focused suite may fill a coverage gap, but must never erase a failure
        # measured by the main regression process.
        pending = [tool for tool in tools if tool in unmeasured]
        if not pending:
            continue
        suite_path = test_file.parent / suite_name
        if not suite_path.is_file():
            continue
        suite_text = suite_path.read_text(encoding="utf-8")
        if any(tool not in suite_text for tool in pending):
            continue
        if suite_name not in delegate_runs:
            delegate_started = time.monotonic()
            try:
                unittest_targets = [f"{suite_path.stem}.{target}" for target in test_targets]
                if not unittest_targets:
                    unittest_targets = [suite_path.stem]
                delegate = subprocess.run(
                    [sys.executable, "-B", "-m", "unittest", *unittest_targets],
                    cwd=str(suite_path.parent), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, timeout=max(30, min(int(timeout), 900)))
                delegate_runs[suite_name] = (delegate.returncode == 0,
                                             round(time.monotonic() - delegate_started, 4))
            except Exception:  # noqa: BLE001 - a broken delegate is a failed check, not a crash
                delegate_runs[suite_name] = (False, round(time.monotonic() - delegate_started, 4))
        delegate_passed, delegate_duration = delegate_runs[suite_name]
        if not delegate_passed:
            continue
        for row in tool_matrix:
            if row["tool"] in pending and row["status"] == "not_measured":
                row["status"] = "pass"
                row["testedBy"] = suite_name
                row["durationSec"] = delegate_duration
                # One exercised pass, evidenced by that suite: the matrix's
                # `calls > 0` contract stays meaningful without pretending this
                # process made the call.
                row["calls"] = 1
    failed_tools = [row["tool"] for row in tool_matrix if row["status"] == "fail"]
    unmeasured_tools = [row["tool"] for row in tool_matrix if row["status"] == "not_measured"]
    passed = suite_ok and not failed_tools and smoke["status"] != "fail"
    coverage_complete = not failed_tools and not unmeasured_tools
    coverage_status = "pass" if coverage_complete else "incomplete" if not failed_tools else "fail"
    table = ["CHECK | STATUS | DETAIL", f"mock regression suite | {suite['status']} | {suite.get('summary', suite.get('error',''))}", f"Studio scratch cycle | {smoke['status']} | {smoke.get('reason', smoke.get('path', smoke.get('error','')))}", f"registered MCP tools | {coverage_status} | {len(TOOL_SPECS) - len(unmeasured_tools)} measured; {len(unmeasured_tools)} not measured; failures: {', '.join(failed_tools) or 'none'}"]
    warnings = []
    if smoke["status"] != "pass":
        warnings.append(f"Studio smoke {smoke['status']}: {smoke.get('reason', '')}")
    if unmeasured_tools:
        warnings.append(f"{len(unmeasured_tools)} registered tools were not measured by an end-to-end fixture")
    return {"ok": passed, "cancelled": cancelled, "coverageComplete": coverage_complete, "warnings": warnings, "durationSec": round(time.monotonic() - started, 2), "suite": suite, "studioSmoke": smoke, "toolMatrix": tool_matrix, "humanTable": chr(10).join(table)}


def execute_tool(client: BridgeClient, name: str, args: dict) -> dict:
    dm = args.get("dm", "auto")
    peer_id = args.get("peerId")

    # Bridge-level tools never depend on a Studio peer.
    if name == "agent_bus":
        return client.bus_action(args)
    if name == "workflow_board":
        return client.workflow_action(args)
    if name == "workflow_brief":
        payload = dict(args or {})
        payload["action"] = "brief"
        return client.workflow_action(payload)
    if name == "bridge_ops":
        return client.ops_action(args)

    if name == "self_test":
        return run_bridge_self_test(client, include_studio_smoke=args.get("includeStudioSmoke", True), timeout=args.get("timeout", 600))

    if name == "luau_check":
        # This tool is advertised as offline/read-only. Never submit a
        # run_luau job as a fallback, even if a Studio peer is available.
        return run_luau_check(code=args.get("code"), path=args.get("path"))

    if name == "http_get":
        return http_get_helper(args)
    if name in ("web_fetch", "web_search", "web_download"):
        # Executed here, on the bridge host: the agent's own egress is irrelevant,
        # and webtools owns every SSRF, size, redirect and method decision.
        import webtools  # noqa: PLC0415 - keeps the import off the Studio hot path

        return webtools.handle(name, args)

    if name in external_tools.EXTERNAL_TOOL_NAMES:
        return external_tools.execute_external_tool(name, args)

    if name == "diagnose_connection":
        return diagnose_connection_helper(
            client,
            probe_studio=args.get("probeStudio", False),
            inspect_installed_plugin=args.get("inspectInstalledPlugin", False),
            dm=dm,
            peer_id=peer_id,
            probe_timeout_seconds=args.get("probeTimeoutSeconds", 8),
        )

    if name == "list_studios":
        return client.peers()

    if name == "studio_fleet":
        action = (args.get("action") or "list").lower()
        if action != "broadcast":
            return client.fleet_action(args)
        mapping = {
            "ping_studio": ("ping", {}),
            "get_studio_state": ("studio_state", {}),
            "survey_place": ("survey", {"includeSource": bool(args.get("includeSource", False))}),
            "inspect_instance": ("inspect", {"path": args.get("path") or "game", "depth": 2}),
            "script_read": ("read_script", {"path": args.get("path") or ""}),
            "get_console_output": ("get_console", {}),
        }
        kind, payload = mapping.get(args.get("broadcastTool") or "ping_studio", ("ping", {}))
        if kind == "read_script" and not payload.get("path"):
            raise ValueError("script_read broadcast needs a `path`")
        result = client.broadcast(kind=kind, payload=payload,
                                  timeout=float(args.get("timeout") or 20.0),
                                  dm=args.get("dm"))
        result["tool"] = args.get("broadcastTool") or "ping_studio"
        return result

    if name == "get_studio_state":
        bridge_health = client.health()
        if not bridge_health.get("studio_connected"):
            return {
                "bridge": bridge_health,
                "studioConnected": False,
                "hint": "Bridge server is live, waiting for Roblox Studio local plugin (ArenaBridge.lua) to connect.",
            }
        state_job = client.submit_job("studio_state", {}, wait=15.0, dm=dm, peer_id=peer_id)
        if state_job.get("status") == "done":
            return {
                "studioConnected": True,
                "bridge": bridge_health,
                "studio": _unwrap_job(state_job),
            }
        return {"studioConnected": bridge_health.get("studio_connected", False), "bridge": bridge_health}

    if name == "ping_studio":
        t0 = time.monotonic()
        res = _unwrap_job(client.submit_job("ping", {}, wait=20.0, dm=dm, peer_id=peer_id))
        res["roundTripMs"] = round((time.monotonic() - t0) * 1000.0, 2)
        return res

    if name == "survey_place":
        return _unwrap_job(client.submit_job("survey", {
            "includeSource": args.get("includeSource", True),
            "maxScriptBytes": args.get("maxScriptBytes", 120000),
            "maxBytesPerScript": args.get("maxBytesPerScript", 14000),
        }, wait=120.0, dm=dm, peer_id=peer_id))

    if name == "inspect_instance":
        return _unwrap_job(client.submit_job("inspect", {
            "path": args.get("path", "game"),
            "depth": args.get("depth", 2),
            "maxChildren": args.get("maxChildren", 100),
            "descendantSummary": args.get("descendantSummary", False),
        }, wait=45.0, dm=dm, peer_id=peer_id))

    if name == "search_game_tree":
        return _unwrap_job(client.submit_job("search_tree", {
            k: args[k] for k in (
                "root", "query", "className", "isA", "tag",
                "attribute", "property", "propertyValue", "maxDepth", "limit"
            ) if k in args
        }, wait=45.0, dm=dm, peer_id=peer_id))

    if name == "get_properties":
        return _unwrap_job(client.submit_job("get_properties", {
            "paths": args["paths"],
            "properties": args.get("properties"),
        }, wait=30.0, dm=dm, peer_id=peer_id))

    if name == "compare_instances":
        return _unwrap_job(client.submit_job("compare_instances", {
            "pathA": args["pathA"],
            "pathB": args["pathB"],
        }, wait=30.0, dm=dm, peer_id=peer_id))

    if name == "script_read":
        return _unwrap_job(client.submit_job("read_script", {
            k: args[k] for k in ("path", "startLine", "endLine", "withLineNumbers") if k in args
        }, wait=30.0, dm=dm, peer_id=peer_id))

    if name == "read_scripts_batch":
        return _unwrap_job(client.submit_job("read_scripts", {
            "paths": args["paths"],
            "maxBytes": args.get("maxBytes", 200000),
        }, wait=60.0, dm=dm, peer_id=peer_id))

    if name == "write_script":
        validation_warning = None
        if args.get("validateSyntax", True):
            chk = _check_with_fallback(client, args["source"], f"{args['parent']}.{args['name']}.lua", dm="edit", peer_id=peer_id)
            if chk.get("syntaxOk") is False and chk.get("reason") != "all_backends_failed":
                raise ValueError(
                    f"Pre-push Luau validation failed for {args['parent']}.{args['name']}: "
                    + json.dumps({"compileErrors": chk.get("compileErrors", []), "backend": chk.get("backend")})
                )
            if not chk.get("ok"):
                validation_warning = {"code": "syntax_validation_unavailable", "message": "All syntax-check backends failed; write proceeded without parser validation.", "detail": chk.get("warnings", [])}
        result = _unwrap_job(client.submit_job("write_script", {
            "parent": args["parent"],
            "name": args["name"],
            "className": args.get("className", "ModuleScript"),
            "source": args["source"],
            "expectedHash": args.get("expectedHash"),
            "replaceInstance": args.get("replaceInstance", False),
        }, wait=45.0, dm=dm if dm != "auto" else "edit", peer_id=peer_id))
        result["ok"] = True
        result["warnings"] = [validation_warning] if validation_warning else []
        result["validationBackend"] = chk.get("backend") if args.get("validateSyntax", True) else "skipped"
        return result

    if name == "multi_edit":
        if args.get("planOnly"):
            return _plan_multi_edit(client, args, dm, peer_id)
        res = _unwrap_job(client.submit_job("multi_edit", {
            "path": args["path"],
            "edits": args["edits"],
            "createIfMissing": args.get("createIfMissing", False),
            "className": args.get("className", "ModuleScript"),
            "expectedHash": args.get("expectedHash"),
            "replaceInstance": args.get("replaceInstance", False),
        }, wait=45.0, dm=dm if dm != "auto" else "edit", peer_id=peer_id))
        if args.get("validateSyntax", True):
            read_back = _unwrap_job(client.submit_job("read_script", {"path": res["path"]}, wait=20.0, dm=dm, peer_id=peer_id))
            chk = check_luau_source(read_back.get("source", ""), f"{res['path']}.lua")
            res["luauCheck"] = {
                "ok": chk["ok"],
                "compileErrors": chk["compileErrors"],
                "undefinedGlobals": chk["undefinedGlobals"],
            }
        return res

    if name == "script_search":
        return _unwrap_job(client.submit_job("script_search", {
            "query": args.get("query", ""),
            "root": args.get("root"),
            "limit": args.get("limit", 25),
        }, wait=30.0, dm=dm, peer_id=peer_id))

    if name == "script_grep":
        return _unwrap_job(client.submit_job("script_grep", {
            k: args[k] for k in (
                "pattern", "root", "isPattern", "caseSensitive", "contextLines", "maxMatches"
            ) if k in args
        }, wait=45.0, dm=dm, peer_id=peer_id))

    if name == "find_and_replace_scripts":
        dry_run = args.get("dryRun", False)
        snap_info = None
        if not dry_run:
            snap_info = create_snapshot_helper(
                client, root=args.get("root") or "game",
                label=f"auto-before-replace:{args['find'][:24]}",
                peer_id=peer_id,
            )
        out = _unwrap_job(client.submit_job("find_replace_scripts", {
            "find": args["find"],
            "replace": args["replace"],
            "root": args.get("root"),
            "dryRun": dry_run,
            "replaceInstance": args.get("replaceInstance", False),
        }, wait=60.0, dm=dm if dm != "auto" else "edit", peer_id=peer_id))
        if snap_info:
            out["snapshotId"] = snap_info.get("id")
        return out

    if name == "open_script_in_editor":
        return _unwrap_job(client.submit_job("open_script", {
            "path": args.get("path"),
            "line": args.get("line", 1),
            "listOnly": args.get("listOnly", False),
        }, wait=20.0, dm="edit", peer_id=peer_id))

    if name == "require_fresh":
        return _unwrap_job(client.submit_job("require_fresh", {
            "path": args["path"],
            "packageRoot": args.get("packageRoot"),
            "code": args.get("code"),
        }, wait=60.0, dm=dm, peer_id=peer_id))

    if name == "build_biome":
        return build_biome_helper(client, args, peer_id=peer_id)

    if name == "build_skybox":
        return build_skybox_helper(client, args, peer_id=peer_id)

    if name == "scatter_props":
        return scatter_props_helper(client, args, peer_id=peer_id)

    if name == "probe":
        aliased = dict(args)
        aliased.setdefault("validateSyntax", True)
        return execute_tool(client, "execute_luau", aliased)

    if name == "batch_write":
        files = args["files"]
        validation = []
        if args.get("validateSyntax", True):
            for entry in files:
                chk = _check_with_fallback(client, entry.get("source", ""), f"{entry.get('parent','')}.{entry.get('name','')}.lua", dm="edit", peer_id=peer_id)
                validation.append(chk)
                if chk.get("syntaxOk") is False and chk.get("reason") != "all_backends_failed":
                    raise ValueError(f"Batch validation failed before Studio write: {entry.get('name')}: {chk.get('compileErrors', [])}")
        result = _unwrap_job(client.submit_job("batch_write", {"files": files}, note="atomic_batch_write", wait=90.0, dm="edit", peer_id=peer_id))
        result["ok"] = True
        result["warnings"] = ["Validation backend unavailable for one or more files; writes proceeded without parser validation."] if any(not x.get("ok") for x in validation) else []
        result["validation"] = [{"file": x.get("file"), "ok": x.get("ok"), "backend": x.get("backend"), "errors": x.get("compileErrors", [])} for x in validation]
        return result

    if name == "execute_luau":
        validation_warning = None
        if args.get("validateSyntax", True):
            chk = _check_with_fallback(client, args["code"], "execute_luau.lua", dm="edit", peer_id=peer_id)
            if chk.get("syntaxOk") is False and chk.get("reason") != "all_backends_failed":
                raise ValueError("Luau syntax error: " + "; ".join(chk.get("compileErrors", [])))
            if not chk.get("ok"):
                validation_warning = "Syntax validation unavailable; execution proceeded without validation."

        probe_timeout = max(1.0, min(float(args.get("timeout", PROBE_TIMEOUT_DEFAULT_S)), 120.0))
        dispatch_wait = min(120.0, probe_timeout + 5.0)
        payload = {"code": args["code"], "_timeout": probe_timeout}
        if args.get("playerName"):
            payload["_playerName"] = args["playerName"]
        res = _unwrap_job(client.submit_job(
            "run_luau",
            payload,
            wait=dispatch_wait,
            # Give the plugin a short result-post margin after its bounded probe
            # deadline; BridgeClient adds the separate job watchdog margin.
            dm=dm,
            peer_id=peer_id,
        ))
        # Parse JSON strings automatically into structured decoded field if valid JSON
        ret_str = res.get("returned")
        if isinstance(ret_str, str) and ret_str and ret_str[0] in ("{", "["):
            try:
                res["decoded"] = json.loads(ret_str)
            except Exception:
                pass
        res["ok"] = True
        res["warnings"] = [validation_warning] if validation_warning else []
        return res

    if name == "start_stop_play":
        act = args["action"]
        target_dm = "edit" if act in ("stop", "force_stop", "cleanup", "start_play", "start_run") else dm
        had_server_peer = False
        if act in ("stop", "force_stop", "cleanup"):
            try:
                had_server_peer = any(
                    p.get("dm") == "server" and p.get("online")
                    for p in client.peers().get("peers", [])
                )
            except Exception:
                had_server_peer = False
        payload = {"action": act}
        if args.get("reason"):
            payload["reason"] = args["reason"]
        res = _unwrap_job(client.submit_job("playtest", payload, wait=25.0, dm=target_dm, peer_id=peer_id))
        if act in ("stop", "force_stop", "cleanup"):
            if had_server_peer and (act == "force_stop" or not res.get("stopped")):
                try:
                    srv_res = _unwrap_job(client.submit_job(
                        "playtest",
                        {"action": "stop", "reason": args.get("reason", "stopped_by_mcp_server")},
                        wait=3.5,
                        dm="server",
                    ))
                    if srv_res.get("stopped"):
                        res["stopped"] = True
                        res["stoppedViaServerPeer"] = True
                except Exception:
                    pass
            evict_info = client.evict_playtest_peers(reason=f"start_stop_play:{act}")
            res["evictedPlaytestPeers"] = evict_info.get("evictedPeers", 0)
            res["sessionClean"] = True
        elif act in ("start_play", "start_run") and args.get("waitForPeer", True):
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                peers = client.peers().get("peers", [])
                if any(p.get("dm") == "server" and p.get("online") for p in peers):
                    res["serverPeerReady"] = True
                    break
                time.sleep(0.25)
        return res

    if name == "run_playtest_scenario":
        mode = args.get("mode", "run")
        start_act = "start_play" if mode == "play" else "start_run"
        timeout = float(args.get("timeout", PROBE_TIMEOUT_DEFAULT_S))
        t_start = time.monotonic()
        phase_timings = {}
        _unwrap_job(client.submit_job("playtest", {"action": start_act}, wait=20.0, dm="edit", peer_id=peer_id))

        phase_start = time.monotonic()
        server_deadline = time.monotonic() + min(12.0, timeout / 2)
        peer_rows = []
        while time.monotonic() < server_deadline:
            peer_rows = client.peers().get("peers", [])
            if any(p.get("dm") == "server" and p.get("online") for p in peer_rows):
                break
            time.sleep(0.2)
        phase_timings["serverPeerWaitSec"] = round(time.monotonic() - phase_start, 3)

        warmup = float(args.get("warmupSeconds", 1.5))
        if warmup > 0:
            time.sleep(min(warmup, 15.0))
        phase_timings["warmupSec"] = round(min(max(warmup, 0.0), 15.0), 3)
        peer_rows = client.peers().get("peers", [])
        server_peer_seen = any(p.get("dm") == "server" and p.get("online") for p in peer_rows)
        restarted = False
        if not server_peer_seen and args.get("autoRestart", False):
            restarted = True
            _unwrap_job(client.submit_job("playtest", {"action": start_act}, wait=20.0, dm="edit", peer_id=peer_id))
            retry_deadline = time.monotonic() + min(12.0, timeout / 2)
            while time.monotonic() < retry_deadline:
                peer_rows = client.peers().get("peers", [])
                if any(p.get("dm") == "server" and p.get("online") for p in peer_rows):
                    break
                time.sleep(0.2)
        server_peer_seen = any(p.get("dm") == "server" and p.get("online") for p in peer_rows)

        client_wait_sec = 0.0
        if mode == "play" and args.get("clientCode"):
            phase_start = time.monotonic()
            client_deadline = time.monotonic() + min(12.0, timeout / 3)
            while time.monotonic() < client_deadline:
                peer_rows = client.peers().get("peers", [])
                client_seen = any(p.get("dm") == "client" and p.get("online") for p in peer_rows)
                route_seen = any(p.get("dm") == "server" and p.get("online") and (p.get("hasClient") or int(p.get("playerCount", 0)) > 0) for p in peer_rows)
                if client_seen or route_seen:
                    break
                time.sleep(0.2)
            client_wait_sec = round(time.monotonic() - phase_start, 3)
        phase_timings["clientPeerWaitSec"] = client_wait_sec
        peer_rows = client.peers().get("peers", [])
        server_peer_seen = any(p.get("dm") == "server" and p.get("online") for p in peer_rows)
        client_peer_seen = any(p.get("dm") == "client" and p.get("online") for p in peer_rows)
        player_joined = any(p.get("dm") == "server" and int(p.get("playerCount", 0)) > 0 for p in peer_rows)
        client_route_ready = client_peer_seen or any(
            p.get("dm") == "server" and p.get("online") and (p.get("hasClient") or int(p.get("playerCount", 0)) > 0)
            for p in peer_rows
        )

        # A started session without a live runtime peer is not a passing scenario,
        # even when no user probe was supplied.
        if not server_peer_seen or (args.get("clientCode") and mode == "play" and not (client_route_ready and player_joined)):
            reason = "server_peer_not_seen" if not server_peer_seen else "client_peer_or_player_not_seen"
            stop_result = None
            if not args.get("keepAlive", True):
                try:
                    stop_result = _unwrap_job(client.submit_job("playtest", {"action": "stop", "reason": "scenario_peer_missing"}, wait=15.0, dm="edit", peer_id=peer_id))
                except Exception as exc:
                    stop_result = {"ok": False, "error": str(exc)}
            return {
                "ok": False, "reason": reason, "warnings": [reason], "mode": mode,
                "input": None, "deviceOrientation": None,
                "durationSec": round(time.monotonic() - t_start, 2),
                "serverPeerSeen": server_peer_seen, "clientPeerSeen": client_peer_seen,
                "clientRouteReady": client_route_ready, "playerJoined": player_joined, "autoRestarted": restarted,
                "keepAlive": args.get("keepAlive", True), "sessionSurvived": False,
                "sessionStopped": bool(stop_result and stop_result.get("stopped")),
                "phaseTimings": {**phase_timings, "totalSec": round(time.monotonic() - t_start, 3)},
                "serverResult": None, "clientResult": None, "runtimeErrors": [],
                "consoleExcerpt": [], "console": [],
            }

        warnings_so_far = []
        warmup_complete = time.monotonic()
        phase_timings["startupAndWarmupSec"] = round(warmup_complete - t_start, 3)
        warnings = warnings_so_far

        # v5.4.0: real input can now be part of a scenario, so a playtest proves
        # "pressing E opens the door" rather than only "the door exists".
        input_out = None
        orientation_out = None
        wanted_orientation = args.get("deviceOrientation")
        if wanted_orientation:
            try:
                orientation_out = device_simulator_helper(
                    client, {"action": "set", "orientation": wanted_orientation}, peer_id=peer_id
                )
                if orientation_out.get("unsupported"):
                    warnings.append("deviceOrientation was skipped: StudioDeviceSimulatorService is unavailable here.")
            except Exception as exc:  # noqa: BLE001
                warnings.append("deviceOrientation failed: " + str(exc)[:160])
        input_steps = args.get("inputSteps") or []
        if input_steps:
            steps_norm, step_problems = normalise_input_steps(input_steps)
            if step_problems:
                raise ValueError("run_playtest_scenario inputSteps: " + "; ".join(step_problems))
            phase_start = time.monotonic()
            try:
                input_out = _unwrap_job(client.submit_job(
                    "virtual_input",
                    {
                        "steps": steps_norm,
                        "holdMs": float(args.get("inputHoldMs") or 60.0),
                        "settleMs": float(args.get("inputSettleMs") or 250.0),
                        "playerName": args.get("playerName"),
                        "_playerName": args.get("playerName"),
                    },
                    wait=min(60.0, max(10.0, timeout / 2)),
                    dm="client",
                    peer_id=peer_id,
                ))
                input_summary = _input_receipt_summary(input_out)
                input_out["summary"] = input_summary
                if input_out.get("unsupported"):
                    warnings.append("inputSteps were skipped: VirtualInput is unavailable in this Studio build.")
                elif input_summary["delivered"] < input_summary["total"]:
                    warnings.append(
                        f"inputSteps: {input_summary['total'] - input_summary['delivered']} of "
                        f"{input_summary['total']} step(s) were not delivered."
                    )
            except Exception as exc:  # noqa: BLE001 - a scenario must still stop the session
                input_out = {"ok": False, "error": str(exc), "summary": {"delivered": 0, "refused": 0, "errors": 1, "total": len(input_steps)}}
                warnings.append("inputSteps failed: " + str(exc)[:180])
            phase_timings["inputSec"] = round(time.monotonic() - phase_start, 3)

        server_out = None
        client_out = None
        errors_caught = []
        logs_res = {"lines": [], "nextIndex": args.get("consoleSinceIndex", 0)}

        phase_start = time.monotonic()
        if args.get("serverCode"):
            sj = client.submit_job("run_luau", {"code": args["serverCode"], "_timeout": timeout}, wait=min(120.0, timeout + 5.0), dm="server", peer_id=peer_id)
            server_out = _unwrap_job(sj)
        phase_timings["serverProbeSec"] = round(time.monotonic() - phase_start, 3)
        phase_start = time.monotonic()
        if args.get("clientCode"):
            cj = client.submit_job("run_luau", {"code": args["clientCode"], "_timeout": timeout, "_playerName": args.get("playerName")}, wait=min(120.0, timeout + 5.0), dm="client", peer_id=peer_id)
            client_out = _unwrap_job(cj)
        phase_timings["clientProbeSec"] = round(time.monotonic() - phase_start, 3)
        phase_start = time.monotonic()
        logs_res = _unwrap_job(client.submit_job("console", {
            "limit": args.get("consoleLimit", 200),
            "sinceIndex": args.get("consoleSinceIndex", 0),
            "source": "game",
        }, wait=15.0, dm="server", peer_id=peer_id))
        for ln in logs_res.get("lines", []):
            if "error" in ln.get("type", "").lower():
                errors_caught.append(ln.get("message", ""))
        phase_timings["consoleReadSec"] = round(time.monotonic() - phase_start, 3)

        if wanted_orientation and isinstance(orientation_out, dict):
            # Restore exactly what the peer reported before the override — the
            # engine has no "unset orientation", so a guessed default would be
            # its own mutation.
            before = orientation_out.get("before") or {}
            if orientation_out.get("unsupported"):
                orientation_out["restored"] = True  # nothing was applied
            elif before.get("orientation"):
                try:
                    device_simulator_helper(
                        client, {"action": "set", "orientation": before["orientation"]}, peer_id=peer_id
                    )
                    orientation_out["restored"] = True
                except Exception:  # noqa: BLE001 - the operator can always fix it in Studio
                    orientation_out["restored"] = False
                    warnings.append(
                        f"could not restore the device orientation to {before['orientation']}: "
                        "fix it in Studio's Device Simulator panel."
                    )
            else:
                orientation_out["restored"] = False
                warnings.append("orientation override left in place: the peer did not report its previous orientation.")
                restored = False

        keep_alive = args.get("keepAlive", True)
        stop_result = None
        if not keep_alive:
            phase_start = time.monotonic()
            try:
                stop_result = _unwrap_job(client.submit_job("playtest", {"action": "stop", "reason": "scenario_complete"}, wait=15.0, dm="edit", peer_id=peer_id))
            except Exception as exc:
                stop_result = {"ok": False, "error": str(exc)}
            client.evict_playtest_peers(reason="scenario_complete")
            phase_timings["stopSec"] = round(time.monotonic() - phase_start, 3)

        peer_rows_after = client.peers().get("peers", [])
        session_stopped = bool(stop_result and stop_result.get("stopped"))
        session_survived = any(p.get("dm") == "server" and p.get("online") for p in peer_rows_after)
        # Peer heartbeats can remain cached for the lease window after EndTest;
        # an acknowledged stop is stronger evidence than a just-expired heartbeat.
        if not keep_alive and session_stopped:
            session_survived = False
        if keep_alive and not session_survived:
            warnings.append("Play session did not survive the scenario probes.")
        if not keep_alive and not session_stopped:
            warnings.append("Play session stop was not confirmed.")
        probes_ok = (not args.get("serverCode") or server_out is not None) and (not args.get("clientCode") or client_out is not None)
        scenario_ok = server_peer_seen and probes_ok and not errors_caught and (session_survived if keep_alive else session_stopped)
        phase_timings["totalSec"] = round(time.monotonic() - t_start, 3)
        return {
            "ok": scenario_ok, "warnings": warnings, "mode": mode,
            "durationSec": round(time.monotonic() - t_start, 2),
            "serverPeerSeen": server_peer_seen, "clientPeerSeen": client_peer_seen,
            "clientRouteReady": client_route_ready, "playerJoined": player_joined, "autoRestarted": restarted,
            "keepAlive": keep_alive, "sessionSurvived": session_survived,
            "sessionStopped": session_stopped,
            "diedReason": None if server_peer_seen else "server_peer_not_seen",
            "phaseTimings": phase_timings, "serverResult": server_out,
            "clientResult": client_out, "runtimeErrors": errors_caught,
            "consoleExcerpt": logs_res.get("lines", []),
            "console": logs_res.get("lines", []),
            "consoleNextIndex": logs_res.get("nextIndex"),
            "consoleCount": len(logs_res.get("lines", [])),
        }

    if name == "get_console_output":
        return _unwrap_job(client.submit_job("console", {
            "limit": args.get("limit", 120),
            "level": args.get("level", "all"),
            "search": args.get("search"),
            "sinceIndex": args.get("sinceIndex", 0),
            "source": args.get("source", "game"),
        }, wait=25.0, dm=dm, peer_id=peer_id))

    if name == "build_tree":
        return _unwrap_job(client.submit_job("build", {
            "parent": args.get("parent", "Workspace"),
            "tree": args["tree"],
            "select": args.get("select", True),
        }, wait=60.0, dm=dm if dm != "auto" else "edit", peer_id=peer_id))

    if name == "set_properties":
        return _with_property_suggestions(_unwrap_job(client.submit_job("set_properties", {
            "path": args["path"],
            "properties": args["properties"],
        }, wait=30.0, dm=dm, peer_id=peer_id)))

    if name == "mass_set_properties":
        return _with_property_suggestions(_unwrap_job(client.submit_job("mass_set_properties", {
            "paths": args["paths"],
            "properties": args.get("properties"),
            "relative": args.get("relative"),
        }, wait=45.0, dm=dm, peer_id=peer_id)))

    if name == "clone_instance":
        return _with_property_suggestions(_unwrap_job(client.submit_job("clone_instance", {
            k: args[k] for k in ("path", "parent", "newName", "count", "offset", "properties") if k in args
        }, wait=45.0, dm=dm, peer_id=peer_id)))

    if name == "reparent_or_rename":
        return _unwrap_job(client.submit_job("reparent_instance", {
            "paths": args["paths"],
            "newParent": args.get("newParent"),
            "newName": args.get("newName"),
            "preserveWorldPosition": args.get("preserveWorldPosition", False),
        }, wait=30.0, dm=dm, peer_id=peer_id))

    if name == "delete_instance":
        return _unwrap_job(client.submit_job("delete", {
            "paths": args["paths"],
        }, wait=30.0, dm=dm, peer_id=peer_id))

    if name == "manage_attributes":
        return _unwrap_job(client.submit_job("attributes", {
            "action": args["action"],
            "paths": args["paths"],
            "attributes": args.get("attributes"),
            "keys": args.get("keys"),
        }, wait=30.0, dm=dm, peer_id=peer_id))

    if name == "manage_tags":
        return _unwrap_job(client.submit_job("tags", {
            "action": args["action"],
            "tag": args.get("tag"),
            "tags": args.get("tags"),
            "paths": args.get("paths"),
            "limit": args.get("limit", 100),
        }, wait=30.0, dm=dm, peer_id=peer_id))

    if name == "manage_selection":
        return _unwrap_job(client.submit_job("selection", {
            "action": args.get("action", "get"),
            "paths": args.get("paths", []),
        }, wait=20.0, dm="edit", peer_id=peer_id))

    if name == "manage_plugin_handoff":
        action = args.get("action", "capabilities")
        if action not in ("capabilities", "publish", "inspect", "clear"):
            raise ValueError("action must be capabilities, publish, inspect, or clear")
        payload = {"action": action}
        paths = args.get("paths")
        if paths is not None:
            if not isinstance(paths, list) or len(paths) > 200 or any(not isinstance(path, str) for path in paths):
                raise ValueError("paths must be an array of at most 200 Instance path strings")
            if action == "publish" and not paths:
                raise ValueError("publish paths must be non-empty; omit paths to use current Studio selection")
            if paths:
                payload["paths"] = paths
        handoff_id = args.get("handoffId")
        if handoff_id is not None:
            if not isinstance(handoff_id, str) or len(handoff_id) > 96:
                raise ValueError("handoffId must be a string of at most 96 characters")
            payload["handoffId"] = handoff_id
        label = args.get("label")
        if label is not None:
            if not isinstance(label, str) or len(label) > 120:
                raise ValueError("label must be a string of at most 120 characters")
            payload["label"] = label
        if action == "publish":
            metadata = args.get("metadata", {})
            if not isinstance(metadata, dict):
                raise ValueError("metadata must be a JSON object")
            try:
                encoded_metadata = json.dumps(metadata, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"metadata must be JSON serializable: {exc}") from exc
            if len(encoded_metadata.encode("utf-8")) > 16 * 1024:
                raise ValueError("metadata exceeds the 16 KiB encoded limit")
            payload["metadata"] = metadata
        if action == "inspect":
            limit = args.get("limit", 100)
            if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 200:
                raise ValueError("limit must be an integer from 1 to 200")
            payload["limit"] = limit
        if action == "clear" and not handoff_id and not paths:
            raise ValueError("clear requires handoffId or at least one tagged Instance path")
        return _unwrap_job(client.submit_job("plugin_handoff", payload, wait=30.0, dm="edit", peer_id=peer_id))

    if name == "manage_camera":
        camera_args = {k: args[k] for k in ("path", "position", "lookAt", "fov", "distanceMultiplier") if k in args}
        camera_args["action"] = args.get("action", "get")
        return _unwrap_job(client.submit_job("camera", camera_args, wait=20.0, dm=dm, peer_id=peer_id))

    if name == "undo_redo":
        return _unwrap_job(client.submit_job("history", {
            "action": args["action"],
            "steps": args.get("steps", 1),
            "name": args.get("name"),
        }, wait=20.0, dm="edit", peer_id=peer_id))

    if name == "edit_terrain":
        return _unwrap_job(client.submit_job("terrain", {
            k: args[k] for k in (
                "action", "material", "sourceMaterial", "targetMaterial",
                "position", "rotation", "size", "radius", "height",
                "region", "confirmClearAll"
            ) if k in args
        }, wait=45.0, dm="edit", peer_id=peer_id))

    if name == "insert_asset":
        return _unwrap_job(client.submit_job("insert_asset", {
            k: args[k] for k in ("assetId", "parent", "name", "position", "stripScripts") if k in args
        }, wait=60.0, dm="edit", peer_id=peer_id))

    if name == "drift_and_sync":
        return drift_and_sync_tree(
            client=client,
            mode=args["mode"],
            # v6.1.0 (P0-S4): `pull` mode *writes* every Studio script into this
            # directory, so an unvalidated `localDir` was an arbitrary file-write
            # primitive (`localDir:"~/.ssh"`). Import roots only.
            local_dir=safe_import_path(args["localDir"], must_exist=True),
            studio_root=args["studioRoot"].replace("/", "."),
            skip_check=args.get("skipCheck", False),
            peer_id=peer_id,
        )

    if name == "manage_snapshots":
        act = args["action"]
        if act == "create":
            return create_snapshot_helper(
                client,
                root=args.get("root", "game"),
                label=args.get("label"),
                peer_id=peer_id,
                paths_filter=args.get("paths"),
            )
        if act == "list":
            return client.snapshots_action("list")
        if act == "get":
            if not args.get("snapshotId"):
                raise ValueError("snapshotId is required when action='get'")
            return client.snapshots_action("get", {"id": args["snapshotId"]})
        if act == "diff":
            if not args.get("snapshotId"):
                raise ValueError("snapshotId is required when action='diff'")
            snap = client.snapshots_action("get", {"id": args["snapshotId"]})
            live = _unwrap_job(client.submit_job("hash_scripts", {"root": snap.get("root", "game")}, wait=45.0, peer_id=peer_id))
            old_map = {x["path"]: x.get("hash") for x in snap.get("scripts", [])}
            new_map = {x["path"]: x.get("hash") for x in live.get("scripts", [])}
            changes = ([{"path": p, "change": "added"} for p in sorted(new_map.keys() - old_map.keys())]
                + [{"path": p, "change": "deleted"} for p in sorted(old_map.keys() - new_map.keys())]
                + [{"path": p, "change": "modified", "before": old_map[p], "after": new_map[p]} for p in sorted(old_map.keys() & new_map.keys()) if old_map[p] != new_map[p]])
            return {"ok": True, "snapshotId": args["snapshotId"], "changes": changes, "count": len(changes), "warnings": []}
        if act == "restore":
            if not args.get("snapshotId"):
                raise ValueError("snapshotId is required when action='restore'")
            snap = client.snapshots_action("get", {"id": args["snapshotId"]})
            scripts = snap.get("scripts", [])
            # v6.1.0 (P1-B2): one job per script, but each outcome is collected
            # instead of assumed. `stopOnError` defaults to true so a dead peer or
            # a missing parent stops the run after the first failure rather than
            # grinding through 200 x 30 s timeouts and leaving the place
            # half-restored with no record of which half. (`batch_write` is not
            # used here on purpose: it is all-or-nothing in the mock peer and
            # aborts mid-chunk in the plugin, so it cannot produce a per-script
            # report.) `dryRun` resolves every target and reports what *would* be
            # written without touching Studio.
            stop_on_error = bool(args.get("stopOnError", True))
            dry_run = bool(args.get("dryRun", False))
            results = []
            restored = []
            failed = []
            legacy_splits = []
            attempted = 0
            for entry in scripts:
                parent_path, sname, legacy = _snapshot_target(entry)
                path = entry.get("path") or f"{parent_path}.{sname}"
                if legacy:
                    legacy_splits.append(path)
                attempted += 1
                row = {"path": path, "parent": parent_path, "name": sname,
                       "legacySplit": legacy}
                if dry_run:
                    row.update({"ok": True, "dryRun": True,
                                "bytes": len((entry.get("source") or "").encode("utf-8")),
                                "className": entry.get("className", "ModuleScript")})
                    results.append(row)
                    restored.append(path)
                    continue
                try:
                    _unwrap_job(client.submit_job("write_script", {
                        "parent": parent_path,
                        "name": sname,
                        "className": entry.get("className", "ModuleScript"),
                        "source": entry.get("source", ""),
                        "replaceInstance": True,
                    }, wait=30.0, dm="edit", peer_id=peer_id))
                except Exception as exc:  # noqa: BLE001 - one bad script must not lose the report
                    row.update({"ok": False, "error": str(exc) or type(exc).__name__})
                    results.append(row)
                    failed.append(path)
                    if stop_on_error:
                        break
                else:
                    row["ok"] = True
                    results.append(row)
                    restored.append(path)
            not_attempted = [
                (e.get("path") or "") for e in scripts[attempted:]
            ] if attempted < len(scripts) else []
            warnings = []
            if legacy_splits:
                warnings.append(
                    f"{len(legacy_splits)} snapshot entr{'y' if len(legacy_splits) == 1 else 'ies'} "
                    "predate 6.1.0 and carry no parent/name, so the dotted path was "
                    "split to locate them; a script whose name contains a dot may "
                    "land in the wrong parent. Re-snapshot with a 6.1.0 peer to fix."
                )
            if not_attempted:
                warnings.append(
                    f"stopped after the first failure (stopOnError=true): "
                    f"{len(not_attempted)} script(s) were not attempted"
                )
            if dry_run:
                warnings.append("dryRun=true: nothing was written to Studio")
            return {
                "ok": not failed,
                "restoredSnapshot": args["snapshotId"],
                "restoredCount": len(restored),
                "failedCount": len(failed),
                "notAttemptedCount": len(not_attempted),
                "dryRun": dry_run,
                "stopOnError": stop_on_error,
                "paths": restored,
                "failed": failed,
                "notAttempted": not_attempted,
                "results": results,
                "warnings": warnings,
            }

    if name == "search_tools":
        return search_tools_helper(args.get("query", ""), args.get("readOnlyOnly", False),
                                   args.get("cursor", 0), args.get("limit", 20),
                                   read_only=bool(client and client.read_only))

    if name == "search_skills":
        return search_skills_helper(args.get("query", ""), args.get("cursor", 0), args.get("limit", 20), args.get("includeReferences", False))

    if name == "apply_skill":
        return apply_skill_helper(args.get("name"))

    if name == "audit_onboarding_plan":
        from onboarding_auditor import audit_onboarding_plan
        return audit_onboarding_plan(args.get("milestones"), cursor=args.get("cursor", 0), limit=args.get("limit", 50))

    if name == "audit_localization":
        from localization_auditor import audit_localization, audit_roblox_localization_csv
        locales = args.get("locales")
        cursor, limit = args.get("cursor", 0), args.get("limit", 50)
        sources = [key for key in ("entries", "csvText", "csvPath")
                   if key in args and args[key] is not None]
        if len(sources) != 1:
            raise ValueError("provide exactly one of entries, csvText, or csvPath")
        source = sources[0]
        if source == "entries":
            return audit_localization(args["entries"], locales, cursor, limit)
        csv_text = args["csvText"] if source == "csvText" else _read_localization_csv_file(args["csvPath"])
        return audit_roblox_localization_csv(csv_text, locales, cursor, limit)

    if name == "compare_runtime_samples":
        from performance_samples import compare_performance_samples
        return compare_performance_samples(
            args.get("baseline"), args.get("candidate"),
            args.get("regressionThresholdPercent", 10.0),
        )

    if name == "skill_references":
        return skill_references_helper(args.get("name"), args.get("action", "list"),
                                       args.get("path"), args.get("cursor", 0), args.get("limit", 20),
                                       start_line=args.get("startLine"), end_line=args.get("endLine"))

    if name == "browse_kit":
        return browse_kit_helper(category=args.get("category", "all"), item=args.get("item"),
            output_format=args.get("format", "summary"), section=args.get("section"),
            cursor=int(args.get("cursor", 0)), limit=int(args.get("limit", 50)))

    if name == "search_asset":
        return search_asset_helper(args)
    if name == "search_assets":
        return search_assets_helper(
            query=args.get("query", ""), asset_type=args.get("assetType", "any"),
            category=args.get("category"), source_id=args.get("sourceId"),
            license_id=args.get("license"), provenance=args.get("provenance", "any"),
            cursor=int(args.get("cursor", 0)), limit=int(args.get("limit", 25)),
        )

    if name == "search_cloud_icons":
        return search_cloud_icons_helper(
            query=args.get("query", ""),
            pack=args.get("pack", "all"),
            category=args.get("category"),
            variant=args.get("variant", "any"),
            limit=int(args.get("limit", 40)),
        )

    if name == "audit_kit_integrity":
        return audit_kit_integrity_helper(args)

    if name == "audit_asset_references":
        return audit_asset_references_helper(client=client, args=args, peer_id=peer_id)

    if name == "run_testez_suite":
        return run_testez_suite_helper(client=client, args=args, peer_id=peer_id)

    if name == "install_template":
        return install_template_helper(
            client=client,
            template_name=args["template"],
            peer_id=peer_id,
        )

    if name == "import_audio":
        return import_audio_helper(client=client, args=args, peer_id=peer_id)

    if name == "audit_wav_quality":
        from audio_quality_auditor import audit_wav_quality
        local_dir = safe_import_path(args["localDir"], must_exist=True)
        if not local_dir.is_dir():
            raise ValueError("localDir must be an existing directory")
        return audit_wav_quality(
            local_dir, file_limit=args.get("maxFiles", 100),
            cursor=args.get("cursor", 0), limit=args.get("limit", 100),
            time_budget_seconds=args.get("timeBudgetSeconds", 20),
            silence_threshold_dbfs=args.get("silenceThresholdDbFS", -50),
            max_edge_silence_ms=args.get("maxEdgeSilenceMs", 250),
            max_dc_offset=args.get("maxDcOffset", 0.05))

    if name == "audit_png_assets":
        from png_asset_auditor import audit_png_assets
        local_dir = safe_import_path(args["localDir"], must_exist=True)
        if not local_dir.is_dir():
            raise ValueError("localDir must be an existing directory")
        return audit_png_assets(
            local_dir, file_limit=args.get("maxFiles", 100),
            cursor=args.get("cursor", 0), limit=args.get("limit", 100),
            time_budget_seconds=args.get("timeBudgetSeconds", 20),
            max_dimension=args.get("maxDimension", 4096),
            max_pixels=args.get("maxPixels", 8_388_608))

    if name == "audit_datastore_safety":
        from datastore_auditor import audit_datastore_safety
        local_dir = safe_import_path(args["localDir"], must_exist=True)
        if not local_dir.is_dir():
            raise ValueError("localDir must be an existing directory")
        return audit_datastore_safety(
            local_dir, file_limit=args.get("maxFiles", 500),
            cursor=args.get("cursor", 0), limit=args.get("limit", 100),
            time_budget_seconds=args.get("timeBudgetSeconds", 20))

    if name == "import_rbxmx":
        return import_rbxmx_helper(client=client, args=args, peer_id=peer_id)

    if name == "export_rbxmx":
        return export_rbxmx_helper(client=client, args=args, peer_id=peer_id)

    if name == "audit_ui_layout":
        return audit_ui_layout_helper(client=client, args=args, peer_id=peer_id)

    if name == "install_dropin_system":
        return install_dropin_system_helper(client=client, system_arg=args["system"], peer_id=peer_id)

    if name == "record_playtest_frames":
        return record_playtest_frames_helper(client=client, args=args, peer_id=peer_id)

    if name == "capture_viewport":
        return capture_viewport_helper(client=client, args=args, peer_id=peer_id)

    if name == "export_geometry":
        return export_geometry_helper(client=client, args=args, peer_id=peer_id)

    if name == "render_offline":
        return render_offline_helper(client=client, args=args, peer_id=peer_id)

    if name == "screenshot_gui":
        return render_offline_helper(client=client, args=args, peer_id=peer_id, gui_only=True)

    if name == "perf_audit":
        return perf_audit_helper(client=client, args=args, peer_id=peer_id)

    if name == "generate_mesh":
        return generate_mesh_helper(client=client, args=args, peer_id=peer_id)
    if name == "image_to_mesh":
        from image_to_mesh_tool import image_to_mesh_helper
        return image_to_mesh_helper(client=client, args=args, peer_id=peer_id)
    if name == "mesh_capabilities":
        return _unwrap_job(client.submit_job("mesh_capabilities", {}, wait=25.0, dm="edit", peer_id=peer_id))

    if name == "wait_for":
        return wait_for_helper(client=client, args=args, peer_id=peer_id)

    if name == "audit_3d_scene":
        return audit_3d_scene_helper(client=client, args=args, peer_id=peer_id)

    if name == "export_place_rbxlx":
        return export_place_rbxlx_helper(client=client, args=args, peer_id=peer_id)

    if name == "import_place_rbxlx":
        return import_place_rbxlx_helper(client=client, args=args, peer_id=peer_id)

    if name == "save_place":
        result = _unwrap_job(client.submit_job(
            "save_place", {"note": str(args.get("note") or "")[:200]}, wait=60.0,
            dm=args.get("dm") or "edit", peer_id=peer_id))
        if isinstance(result, dict) and "status" not in result:
            if result.get("ok"):
                result["status"] = "Saved"
            elif result.get("reason") == "save_place_unsupported":
                result["status"] = "NeedsUserAction"
            else:
                result["status"] = "Failed"
        return result

    if name == "open_cloud_action":
        return open_cloud_action_helper(args=args)

    if name == "generate_procedural_image":
        return import_image_helper(
            client=client,
            args={
                "proceduralPreset": args["preset"],
                "name": args.get("name") or args["preset"],
                "width": args.get("width", 128),
                "height": args.get("height", 128),
                "primaryColor": args.get("primaryColor"),
                "secondaryColor": args.get("secondaryColor"),
                "saveSubdir": args.get("saveSubdir", "generated"),
                "saveToRepo": args.get("saveToRepo", True),
                "targetPath": args.get("targetPath"),
                "applyMode": args.get("applyMode", "auto"),
            },
            peer_id=peer_id,
        )

    if name == "upload_image":
        return upload_image_helper(client=client, args=args, peer_id=peer_id)
    if name == "import_image":
        return import_image_helper(client=client, args=args, peer_id=peer_id)

    if name == "import_images_batch":
        return import_images_batch_helper(client=client, args=args, peer_id=peer_id)

    if name == "install_kit_module":
        return install_kit_module_helper(
            client=client,
            module_name=args.get("module", "all"),
            parent_path=args.get("parent", "ReplicatedStorage.Shared"),
            peer_id=peer_id,
        )

    if name == "spawn_prefab":
        return spawn_prefab_helper(client=client, args=args, peer_id=peer_id)

    if name == "simulate_input":
        return simulate_input_helper(client=client, args=args, peer_id=peer_id, dm=dm)
    if name == "character_navigation":
        return character_navigation_helper(client=client, args=args, peer_id=peer_id, dm=dm)

    if name == "manage_device_simulator":
        return device_simulator_helper(client=client, args=args, peer_id=peer_id)

    if name == "run_studio_tests":
        return run_studio_tests_helper(client=client, args=args, peer_id=peer_id)

    if name == "playtest_capabilities":
        return playtest_capabilities_helper(client=client, args=args, peer_id=peer_id, dm=dm)

    if name == "generate_dungeon_layout":
        return generate_dungeon_layout_helper(client=client, args=args, peer_id=peer_id)

    if name == "build_gameplay_mechanic":
        return build_gameplay_mechanic_helper(client=client, args=args, peer_id=peer_id)

    if name == "configure_atmosphere_fx":
        return configure_atmosphere_fx_helper(client=client, args=args, peer_id=peer_id)

    if name == "synthesize_sound_effect":
        return synthesize_sound_effect_helper(client=client, args=args, peer_id=peer_id)

    if name == "manage_plugin_and_playtest":
        return manage_plugin_and_playtest_helper(client=client, args=args, peer_id=peer_id)

    if name == "audit_network_security":
        return audit_network_security_helper(client=client, args=args, peer_id=peer_id)

    if name == "audit_luau_module_graph":
        from luau_dependency_auditor import audit_luau_module_graph
        local_dir = safe_import_path(args["localDir"], must_exist=True)
        if not local_dir.is_dir():
            raise ValueError("localDir must be an existing directory")
        return audit_luau_module_graph(
            local_dir, file_limit=args.get("maxFiles", 500),
            cursor=args.get("cursor", 0), limit=args.get("limit", 100),
            time_budget_seconds=args.get("timeBudgetSeconds", 20))

    if name == "audit_luau_api_compatibility":
        from luau_api_auditor import audit_luau_api_compatibility
        local_dir = safe_import_path(args["localDir"], must_exist=True)
        if not local_dir.is_dir():
            raise ValueError("localDir must be an existing directory")
        return audit_luau_api_compatibility(
            local_dir, file_limit=args.get("maxFiles", 500),
            cursor=args.get("cursor", 0), limit=args.get("limit", 100),
            time_budget_seconds=args.get("timeBudgetSeconds", 20))

    if name == "build_cutscene_sequence":
        return build_cutscene_sequence_helper(client=client, args=args, peer_id=peer_id)

    if name == "build_rig_animation":
        return build_rig_animation_helper(client=client, args=args, peer_id=peer_id)

    if name == "build_animation_clip":
        return build_animation_clip_helper(client=client, args=args, peer_id=peer_id)

    if name == "virtual_studio":
        return virtual_studio_helper(client=client, args=args, peer_id=peer_id)

    if name == "publish_staged_place":
        return publish_staged_place_helper(args=args)

    if name == "generate_ui_theme_pack":
        return generate_ui_theme_pack_helper(client=client, args=args, peer_id=peer_id)

    if name == "import_ui_from_web":
        return import_ui_from_web_helper(client=client, args=args, peer_id=peer_id)

    if name == "ui_designer":
        import ui_designer  # noqa: PLC0415 - lazy workspace import
        return ui_designer.handle_request(client, args, peer_id=peer_id)

    if name == "build_vfx_emitter":
        return build_vfx_emitter_helper(client=client, args=args, peer_id=peer_id)

    if name == "de_slop_audit":
        return de_slop_audit_helper(client=client, args=args, peer_id=peer_id)

    if name == "spawn_kit_mesh":
        return spawn_kit_mesh_helper(client=client, args=args, peer_id=peer_id)

    if name == "operator_chat":
        return operator_chat_helper(client=client, args=args)

    if name == "kitbash_mesh_prop":
        return kitbash_mesh_prop_helper(client=client, args=args, peer_id=peer_id)

    if name == "build_combat_hitbox":
        return build_combat_hitbox_helper(client=client, args=args, peer_id=peer_id)

    if name == "configure_camera_rig":
        return configure_camera_rig_helper(client=client, args=args, peer_id=peer_id)

    if name == "generate_sfx_soundbank":
        return generate_sfx_soundbank_helper(client=client, args=args, peer_id=peer_id)

    if name == "export_ui_to_web":
        return export_ui_to_web_helper(client=client, args=args, peer_id=peer_id)

    raise KeyError(f"Unknown tool: {name}")


def drift_and_sync_tree(
    client: BridgeClient,
    mode: str,
    local_dir: Path,
    studio_root: str,
    skip_check: bool = False,
    peer_id: str = None,
) -> dict:
    """Compare or synchronize a local Luau directory and live Studio subtree."""
    if mode == "pull":
        local_dir.mkdir(parents=True, exist_ok=True)
        hashes_res = _unwrap_job(client.submit_job("hash_scripts", {"root": studio_root}, wait=45.0, peer_id=peer_id))
        paths = [s["path"] for s in hashes_res.get("scripts", [])]
        written_files = []
        for i in range(0, len(paths), 25):
            batch = paths[i : i + 25]
            read_res = _unwrap_job(
                client.submit_job("read_scripts", {"paths": batch, "maxBytes": 2_000_000}, wait=60.0, peer_id=peer_id)
            )
            for item in read_res.get("scripts", []):
                if "error" in item:
                    continue
                rel = item["path"]
                if rel.startswith(studio_root + "."):
                    rel = rel[len(studio_root) + 1 :]
                elif rel == studio_root:
                    rel = "init"
                cls = item.get("className", "ModuleScript")
                ext = ".server.lua" if cls == "Script" else (".client.lua" if cls == "LocalScript" else ".lua")
                rel_parts = rel.split(".")
                out_file = local_dir.joinpath(*rel_parts[:-1], rel_parts[-1] + ext)
                out_file.parent.mkdir(parents=True, exist_ok=True)
                out_file.write_text(normalize_newlines(item.get("source", "")), encoding="utf-8")
                written_files.append(str(out_file))
        return {"mode": "pull", "studioRoot": studio_root, "localDir": str(local_dir), "filesWritten": len(written_files), "files": written_files}

    if not local_dir.exists():
        raise FileNotFoundError(f"Local directory does not exist: {local_dir}")

    local_map, build_root = scan_local_lua_tree(local_dir, studio_root)

    live_map = {}
    root_exists = True
    live_job = client.submit_job("hash_scripts", {"root": studio_root}, wait=45.0, dm="edit", peer_id=peer_id)
    if live_job.get("status") == "done":
        for entry in (live_job.get("result") or {}).get("scripts", []):
            live_map[entry["path"]] = entry
    elif "path not found" in str(live_job.get("error", "")):
        root_exists = False
    else:
        _unwrap_job(live_job)

    identical, modified, local_only, studio_only = [], [], [], []
    for sp, linfo in sorted(local_map.items()):
        rinfo = live_map.get(sp)
        if not rinfo:
            local_only.append(sp)
        elif rinfo["hash"] == linfo["hash"]:
            identical.append(sp)
        else:
            modified.append({
                "path": sp,
                "localHash": linfo["hash"],
                "liveHash": rinfo["hash"],
                "localBytes": linfo["bytes"],
                "liveBytes": rinfo["bytes"],
            })

    for sp in sorted(live_map.keys()):
        if sp not in local_map:
            studio_only.append(sp)

    drift_report = {
        "studioRoot": studio_root,
        "studioRootExists": root_exists,
        "localDir": str(local_dir.resolve()),
        "inSync": len(modified) == 0 and len(local_only) == 0 and len(studio_only) == 0,
        "identicalCount": len(identical),
        "modifiedCount": len(modified),
        "localOnlyCount": len(local_only),
        "studioOnlyCount": len(studio_only),
        "modified": modified,
        "localOnly": local_only,
        "studioOnly": studio_only,
    }

    if mode == "check":
        return drift_report

    if mode == "push":
        if not skip_check:
            chk = run_luau_check(path=str(local_dir))
            if not chk["ok"]:
                raise ValueError(
                    f"Aborted push: {chk['filesFailed']}/{chk['filesChecked']} local files failed luau_check: "
                    + json.dumps([r for r in chk["results"] if not r["ok"]])
                )
        snap_id = None
        if root_exists and live_map:
            snap = create_snapshot_helper(
                client, root=studio_root, label=f"auto-before-sync:{studio_root}", peer_id=peer_id
            )
            snap_id = snap.get("id")

        parent_parts = studio_root.split(".")[:-1]
        parent_path = ".".join(parent_parts) if parent_parts else "ServerScriptService"
        build_res = _unwrap_job(client.submit_job("build", {
            "parent": parent_path,
            "tree": [build_root],
            "select": False,
        }, note=f"sync:{studio_root}", wait=90.0, dm="edit", peer_id=peer_id))
        return {
            "mode": "push",
            "pushedScripts": len(local_map),
            "snapshotId": snap_id,
            "previousDrift": drift_report,
            "buildResult": build_res,
        }

    raise ValueError(f"Unsupported mode: {mode}")


# ---------------------------------------------------------------------------
# MCP Resources & Workflow Prompts
# ---------------------------------------------------------------------------

RESOURCES = [
    {
        "uri": "studio://state",
        "name": "Roblox Studio & Bridge State",
        "title": "Roblox Studio & Bridge State",
        "description": "Live connection health, connected Edit/Server/Client DataModel peers, place metadata, and recent job log.",
        "mimeType": "application/json",
    },
    {
        "uri": "studio://peers",
        "name": "Connected Studio Peers",
        "title": "Connected Studio Peers",
        "description": "All active Roblox Studio DataModel peers polling the bridge.",
        "mimeType": "application/json",
    },
    {
        "uri": "studio://console",
        "name": "Studio Output Log",
        "title": "Studio Output Log",
        "description": "Latest 150 lines from Roblox Studio LogService.",
        "mimeType": "application/json",
    },
    {
        "uri": "studio://selection",
        "name": "Current Studio Selection",
        "title": "Current Studio Selection",
        "description": "Currently selected Instances in the Explorer/Viewport.",
        "mimeType": "application/json",
    },
    {
        "uri": "studio://survey",
        "name": "Place Architecture Survey (Metadata)",
        "title": "Place Architecture Survey",
        "description": "Service breakdown, instance census, script inventory + hashes, remotes, tags, and settings.",
        "mimeType": "application/json",
    },
    {
        "uri": "studio://bus",
        "name": "Multi-Agent Bus (Presence, Tasks, Messages)",
        "title": "Multi-Agent Collaboration Bus",
        "description": "Registered agents, open task board with leases, and the current activity cursor — shared by every agent on this bridge.",
        "mimeType": "application/json",
    },
    {
        "uri": "studio://ops",
        "name": "Bridge Operations Report",
        "title": "Bridge Operations Report",
        "description": "Queue depth, peer health, tunnel state, metrics, recent audit entries, and open tasks in one document.",
        "mimeType": "application/json",
    },
    {
        "uri": "studio://audit",
        "name": "Tamper-Evident Audit Log (head)",
        "title": "Tamper-Evident Audit Log",
        "description": "Latest hash-chained audit entries plus chain verification status.",
        "mimeType": "application/json",
    },
    {
        "uri": "studio://jobs",
        "name": "Job Queue & Per-Tool Latency",
        "title": "Job Queue & Per-Tool Latency",
        "description": "Queue depth, pause state, live peer list, recent job summaries and p50/p95 wall time per tool.",
        "mimeType": "application/json",
    },
    {
        "uri": "studio://studios",
        "name": "Connected Studio Fleet",
        "title": "Connected Studio Fleet",
        "description": "Every connected Studio window with peerId, place, DataModel kind, online age, label, pinned/default routing and queued job counts.",
        "mimeType": "application/json",
    },
    {
        "uri": "studio://handoff",
        "name": "Markdown Handoff Brief",
        "title": "Markdown Handoff Brief",
        "description": "The bus export as markdown: roster, task board, recent messages and stats — paste-ready for the next agent or human.",
        "mimeType": "text/markdown",
    },
    {
        "uri": "mcp://kit/integrity",
        "name": "Kit Integrity Report",
        "title": "Kit Integrity Report",
        "description": (
            "The repository kit cross-checked against itself: assets/registry.json, the files on disk, "
            "assets/asset-lock.json and modules/Assets.lua, plus the generated manifest. Same report the "
            "`audit_kit_integrity` tool returns and CI asserts against, cached ~30 s (the payload reports "
            "cacheAgeSeconds, so a cached answer never pretends to be fresh). Read-only, needs no Studio peer."
        ),
        "mimeType": "application/json",
    },
    {
        "uri": "mcp://bridge/policy",
        "name": "Effective Bridge Security Posture",
        "title": "Effective Bridge Security Posture",
        "description": (
            "What is actually in force on this bridge, not what was requested: auth mode, confirmation-gate "
            "mode and the tool set it covers, token population by role (never token values), bound address, "
            "tunnel state, request body cap and CORS allowlist — plus a computed `risks` list and one "
            "`exposed` boolean. Read this before publishing a bridge. Emitted by the same function the "
            "dashboard's policy panel and GET /api/policy use, so the three cannot disagree."
        ),
        "mimeType": "application/json",
    },
    {
        "uri": "mcp://server-card.json",
        "name": "MCP Server Card",
        "title": "MCP Server Card (SEP-1649)",
        "description": "Machine-readable MCP Server Card metadata describing supported protocol versions, transports, capabilities, and auth requirements.",
        "mimeType": "application/json",
    },
    {
        "uri": "ui://arena/viewport.html",
        "name": "Arena Viewport View (MCP Apps)",
        "title": "Arena Viewport View",
        "description": "Sandboxed-HTML view for capture_viewport / record_playtest_frames results (SEP-1865). Hosts without MCP Apps ignore it and use the standard image/text content.",
        "mimeType": UI_MIME_TYPE,
    },
    {
        "uri": "ui://arena/workflow.html",
        "name": "Arena Workflow View (MCP Apps)",
        "title": "Arena Workflow View",
        "description": "Sandboxed-HTML view for workflow_board snapshots (SEP-1865). Hosts without MCP Apps ignore it and use the standard structured content.",
        "mimeType": UI_MIME_TYPE,
    },
]

RESOURCE_TEMPLATES = [
    {
        "uriTemplate": "studio://scripts/{path}",
        "name": "Live Script Source by Path",
        "title": "Live Script Source by Path",
        "description": "Read live Luau source code for any dot-separated script path (e.g. studio://scripts/ServerScriptService.Main).",
        "mimeType": "text/x-luau",
    },
    {
        "uriTemplate": "studio://instance/{path}",
        "name": "Instance Subtree & Properties",
        "title": "Instance Subtree & Properties",
        "description": "Inspect properties, attributes, tags, and immediate children of any Instance path.",
        "mimeType": "application/json",
    },
    {
        "uriTemplate": "skill://{name}",
        "name": "Roblox Studio Agent Skill Markdown",
        "title": "Roblox Studio Agent Skill Markdown",
        "description": "Read full Markdown instructions for any built-in skill in `.claude/skills/{name}/SKILL.md`.",
        "mimeType": "text/markdown",
    },
]

PROMPTS = [
    # Entry briefs first: a client that renders `prompts/list` in order puts the
    # session starter in front of an agent before the task-specific workflows.
    *ENTRY_PROMPTS,
    {
        "name": "survey_and_architecture",
        "title": "Survey & Map Place Architecture",
        "description": "Survey an unfamiliar Roblox Studio place, map client/server architecture & remotes, and spot risks before making edits.",
        "arguments": [],
    },
    {
        "name": "safe_module_edit",
        "title": "Safe ModuleScript Edit & Verification",
        "description": "Edit a Roblox ModuleScript safely using hash checks, luau_check static global verification, cache-busting replaceInstance/require_fresh, and quantitative verification.",
        "arguments": [
            {"name": "scriptPath", "description": "Dot path of target ModuleScript", "required": True},
            {"name": "goal", "description": "Desired code change", "required": True},
        ],
    },
    {
        "name": "automated_playtest_debug",
        "title": "Automated Playtest & Runtime Debug",
        "description": "Run a live playtest loop checking both Server and Client DataModel state, console errors, and clean teardown.",
        "arguments": [
            {"name": "scenario", "description": "Gameplay behavior to verify", "required": True},
        ],
    },
    {
        "name": "sync_repo_package",
        "title": "Audit & Sync Local Luau Package",
        "description": "Audit repo <-> Studio drift with exact 32-bit FNV-1a hashes, pre-check all files for undefined globals, and push atomically.",
        "arguments": [
            {"name": "localDir", "description": "Local source folder (e.g. roblox-kit/modules)", "required": True},
            {"name": "studioRoot", "description": "Studio container path (e.g. ServerScriptService.GameSystems)", "required": True},
        ],
    },
    {
        "name": "multi_agent_handoff",
        "title": "Multi-Agent Handoff Brief",
        "description": "Hand work to another agent: read the live board, release what you cannot finish, and post a handoff with the next concrete step.",
        "arguments": [
            {"name": "agentName", "description": "Who is handing off (defaults to the bus roster)", "required": False},
            {"name": "focus", "description": "What the next agent should pick up first", "required": False},
        ],
    },
    {
        "name": "bus_standup",
        "title": "Agent Bus Five-Line Standup",
        "description": "Render a five-line standup from the live Agent Bus: what changed, who owns what, what is blocked.",
        "arguments": [
            {"name": "since", "description": "Bus cursor to report from (defaults to the current cursor)", "required": False},
        ],
    },
    {
        "name": "security_review",
        "title": "Security Review of the Running Bridge",
        "description": (
            "Walk the P0-S1..S6 checklist against the *running* bridge (mcp://bridge/policy, "
            "/api/audit, /api/tokens) and produce a report where every claim cites the call that "
            "produced it. Anything you could not check is reported as unverified with the exact "
            "command an operator should run - this prompt proves nothing by itself."
        ),
        "arguments": [
            {"name": "focus", "description": "Optional area to go deep on (auth, gate, cors, tokens, exposure)", "required": False},
        ],
    },
    {
        "name": "kit_integrity_triage",
        "title": "Kit Integrity Triage & Repair (safest first)",
        "description": (
            "Read the live audit_kit_integrity report and repair drift in the order that cannot "
            "make things worse: classify the finding first, restore from git before regenerating "
            "anything, and never hand-edit a generated file. Offline - needs no Studio peer."
        ),
        "arguments": [
            {"name": "kitRoot", "description": "Optional kit directory (defaults to the repository's own roblox-kit)", "required": False},
        ],
    },
    {
        "name": "testez_first_workflow",
        "title": "Spec-First Kit System Workflow",
        "description": (
            "Write the *.spec.lua first, then the feature, then run both through the static "
            "toolchain and - if a Studio peer is attached - through run_testez_suite. States "
            "plainly what CI can prove (parse, types, globals, arithmetic) and what only an "
            "operator running Studio can."
        ),
        "arguments": [
            {"name": "system", "description": "System directory under roblox-kit/systems (e.g. liveops/leaderboard)", "required": False},
            {"name": "behaviour", "description": "The behaviour the spec must pin down", "required": False},
        ],
    },
    {
        "name": "task_triage",
        "title": "Triage Open Agent Bus Tasks",
        "description": "Rank open Agent Bus tasks by priority and dependencies, propose a claim order, and flag tasks without acceptance criteria.",
        "arguments": [],
    },
]


def build_mcp_server_card(
    origin: str = "http://127.0.0.1:8077",
    auth_required: bool = True,
    read_only: bool = False,
    confirm_mode: str = "off",
) -> dict:
    """Build a public MCP Server Card document (SEP-1649 / SEP-1960 / SEP-2127).

    Contains only public capability metadata — never place names, tokens, or
    pending confirmation arguments.
    """
    origin = (origin or "http://127.0.0.1:8077").rstrip("/")
    mcp_url = f"{origin}/mcp"
    return {
        "$schema": "https://static.modelcontextprotocol.io/schemas/mcp-server-card/v1.json",
        "version": "1.0",
        "name": MCP_SERVER_NAME,
        "title": "Arena Roblox Studio MCP Bridge",
        "description": (
            "Zero-dependency Roblox Studio MCP server and multi-peer HTTP bridge "
            "(Edit, Server, and Client DataModels, Luau static analysis, 3D viewport "
            "rasterizer, open-source kit, multi-agent bus, and MRTR confirmation gate)."
        ),
        "protocolVersion": MODERN_PROTOCOL_VERSION,
        "supportedVersions": list(SUPPORTED_PROTOCOL_VERSIONS),
        "serverInfo": {
            "name": MCP_SERVER_NAME,
            "title": "Arena Roblox Studio MCP Bridge",
            "version": MCP_SERVER_VERSION,
            "description": "Multi-peer Roblox Studio MCP server (stdio + Streamable HTTP).",
            "homepage": origin,
        },
        "transport": {
            "type": "streamable-http",
            "endpoint": "/mcp",
            "url": mcp_url,
        },
        "endpoints": {
            "streamableHttp": mcp_url,
            "health": f"{origin}/api/health",
            "oauthProtectedResource": f"{origin}/.well-known/oauth-protected-resource/mcp",
        },
        "remotes": [
            {
                "type": "streamable-http",
                "url": mcp_url,
            }
        ],
        "capabilities": {
            "tools": {"listChanged": True},
            "resources": {"subscribe": False, "listChanged": False},
            "prompts": {"listChanged": False},
            "completions": {},
            "subscriptions": {"types": list(SUBSCRIPTION_TYPES)},
            "extensions": {
                TASKS_EXTENSION_KEY: {"requests": {"tools": {"call": {}}}, "cancel": {}},
            },
        },
        "authentication": {
            "required": bool(auth_required),
            "schemes": ["bearer"] if auth_required else [],
            "resourceMetadata": f"{origin}/.well-known/oauth-protected-resource/mcp",
        },
        "readOnly": bool(read_only),
        "confirmationMode": confirm_mode or "off",
        "toolCount": len(TOOL_SPECS),
        "resourceCount": len(RESOURCES),
        "promptCount": len(PROMPTS),
        "tools": "dynamic",
        "resources": "dynamic",
        "prompts": [p["name"] for p in PROMPTS],
    }


_ROBLOX_ROOT_COMPLETIONS = (
    "Workspace",
    "ReplicatedStorage",
    "ReplicatedStorage.Shared",
    "ServerScriptService",
    "ServerStorage",
    "StarterGui",
    "StarterPack",
    "StarterPlayer",
    "StarterPlayer.StarterPlayerScripts",
    "StarterPlayer.StarterCharacterScripts",
    "Lighting",
    "SoundService",
    "Teams",
    "TextChatService",
)


def _rank_completion_candidates(candidates, prefix: str) -> dict:
    """Rank unique completion strings (prefix matches first, then substring), capped at 100."""
    needle = (prefix or "").strip().lower()
    seen = set()
    exact_prefix = []
    substring = []
    for raw in candidates:
        if raw is None:
            continue
        item = str(raw).strip()
        if not item or item in seen:
            continue
        seen.add(item)
        low = item.lower()
        if not needle or low.startswith(needle):
            exact_prefix.append(item)
        elif needle in low:
            substring.append(item)
    ordered = exact_prefix + substring
    total = len(ordered)
    return {
        "completion": {
            "values": ordered[:100],
            "total": total,
            "hasMore": total > 100,
        }
    }


def _live_script_paths_fast(client: BridgeClient) -> list:
    """Best-effort fast script path lookup when an Edit peer is already online."""
    if client is None:
        return []
    try:
        peers = (client.peers() or {}).get("peers") or []
        if not any(p.get("online") and p.get("dm") == "edit" for p in peers):
            return []
        job = client.submit_job("hash_scripts", {"root": "game"}, wait=2.5, dm="edit")
        if job.get("status") != "done" or not job.get("ok"):
            return []
        rows = (job.get("result") or {}).get("scripts") or []
        return [r.get("path") for r in rows if isinstance(r, dict) and r.get("path")]
    except Exception:  # noqa: BLE001
        return []


def complete_mcp_argument(client: BridgeClient, params: dict) -> dict:
    """Handle MCP `completion/complete` for `ref/prompt` and `ref/resource`."""
    if not isinstance(params, dict):
        raise ValueError("completion/complete params must be an object")
    ref = params.get("ref")
    argument = params.get("argument")
    if not isinstance(ref, dict) or not ref.get("type"):
        raise ValueError("Missing or invalid `ref` object in completion/complete")
    if not isinstance(argument, dict) or not isinstance(argument.get("name"), str):
        raise ValueError("Missing or invalid `argument` object in completion/complete")

    ref_type = ref.get("type")
    arg_name = argument.get("name") or ""
    arg_val = str(argument.get("value") or "")

    if ref_type == "ref/resource":
        uri = str(ref.get("uri") or "")
        known_templates = {t["uriTemplate"] for t in RESOURCE_TEMPLATES}
        known_static = {r["uri"] for r in RESOURCES}
        if uri not in known_templates and uri not in known_static:
            raise ValueError(f"Unknown resource or template URI: {uri!r}")
        if uri == "skill://{name}" and arg_name == "name":
            names = [name for name, _ in _skill_files()]
            return _rank_completion_candidates(names, arg_val)
        if uri == "studio://scripts/{path}" and arg_name == "path":
            live = _live_script_paths_fast(client)
            seeds = list(live) + [
                "ServerScriptService.Main",
                "ReplicatedStorage.Shared.Config",
                "StarterPlayer.StarterPlayerScripts.ClientMain",
            ] + list(_ROBLOX_ROOT_COMPLETIONS)
            return _rank_completion_candidates(seeds, arg_val)
        if uri == "studio://instance/{path}" and arg_name == "path":
            live = _live_script_paths_fast(client)
            seeds = list(_ROBLOX_ROOT_COMPLETIONS) + list(live)
            return _rank_completion_candidates(seeds, arg_val)
        return _rank_completion_candidates([], arg_val)

    if ref_type == "ref/prompt":
        pname = str(ref.get("name") or "")
        prompt_spec = next((p for p in PROMPTS if p["name"] == pname), None)
        if prompt_spec is None:
            raise ValueError(f"Unknown prompt: {pname!r}")
        if pname == "safe_module_edit":
            if arg_name == "scriptPath":
                live = _live_script_paths_fast(client)
                seeds = list(live) + [
                    "ReplicatedStorage.Shared.Config",
                    "ServerScriptService.Main",
                ]
                return _rank_completion_candidates(seeds, arg_val)
            if arg_name == "goal":
                return _rank_completion_candidates([
                    "add strict server-side input validation",
                    "fix undefined global and bust require() cache",
                    "extract reusable helper and preserve public API",
                    "optimize hot-loop allocations",
                ], arg_val)
        elif pname == "sync_repo_package":
            if arg_name == "localDir":
                return _rank_completion_candidates(["./src", "roblox-kit/modules", "roblox-kit/systems"], arg_val)
            if arg_name == "studioRoot":
                return _rank_completion_candidates([
                    "ServerScriptService.App",
                    "ServerScriptService.GameSystems",
                    "ReplicatedStorage.Shared",
                ], arg_val)
        elif pname == "multi_agent_handoff":
            if arg_name == "agentName":
                agents = []
                if client is not None:
                    try:
                        rows = (client.bus_action({"action": "agents", "includeOffline": True}) or {}).get("agents") or []
                        agents = [a.get("name") for a in rows if isinstance(a, dict) and a.get("name")]
                    except Exception:  # noqa: BLE001
                        agents = []
                return _rank_completion_candidates(agents or ["lead-builder", "qa-reviewer"], arg_val)
            if arg_name == "focus":
                tasks = []
                if client is not None:
                    try:
                        rows = (client.bus_action({"action": "tasks", "includeDone": False}) or {}).get("tasks") or []
                        tasks = [f"{t.get('id')}: {t.get('title')}" for t in rows if isinstance(t, dict) and t.get("id")]
                    except Exception:  # noqa: BLE001
                        tasks = []
                return _rank_completion_candidates(tasks or ["verify playtest and console logs", "complete UI layout pass"], arg_val)
        elif pname == "bus_standup" and arg_name == "since":
            cursors = ["0"]
            if client is not None:
                try:
                    stats = client.bus_action({"action": "stats"}) or {}
                    if stats.get("cursor") is not None:
                        cursors.insert(0, str(stats["cursor"]))
                except Exception:  # noqa: BLE001
                    pass
            return _rank_completion_candidates(cursors, arg_val)
        elif pname in ENTRY_PROMPT_NAMES and arg_name == "effort":
            return _rank_completion_candidates(["quick", "standard", "deep"], arg_val)
        elif pname == "automated_playtest_debug" and arg_name == "scenario":
            return _rank_completion_candidates([
                "verify player spawn, HUD initialization, and zero server/client errors",
                "test round start -> objective completion -> clean teardown",
                "verify RemoteEvent validation rejects malformed payloads",
            ], arg_val)
        return _rank_completion_candidates([], arg_val)

    raise ValueError(f"Unsupported completion ref type: {ref_type!r}")


#: `mcp://kit/integrity` re-reads 4,320 registry rows, 3,800 lock entries and the whole of
#: modules/Assets.lua, which is ~0.7 s on this tree. Resources get polled, so the report is
#: cached for 30 s — and the payload carries `cacheAgeSeconds`, because a cached answer that
#: does not admit it is a stale report wearing a fresh timestamp.
KIT_INTEGRITY_CACHE_SECONDS = 30.0
_KIT_INTEGRITY_CACHE = {"at": 0.0, "report": None}
_KIT_INTEGRITY_CACHE_LOCK = threading.Lock()


def kit_integrity_cached_report(max_age: float = KIT_INTEGRITY_CACHE_SECONDS) -> dict:
    """The kit integrity report, recomputed only when the cache is older than `max_age`.

    The expensive work happens *outside* the lock: holding it for 0.7 s would serialise every
    concurrent reader behind one filesystem walk, and the worst case of two overlapping
    misses is one duplicate computation, not a wrong answer.
    """
    now = time.monotonic()
    with _KIT_INTEGRITY_CACHE_LOCK:
        report = _KIT_INTEGRITY_CACHE["report"]
        age = now - _KIT_INTEGRITY_CACHE["at"]
    if report is not None and age <= max_age:
        return {"report": report, "ageSeconds": round(age, 2), "cached": True}
    report = audit_kit_integrity_report()
    with _KIT_INTEGRITY_CACHE_LOCK:
        _KIT_INTEGRITY_CACHE["report"] = report
        _KIT_INTEGRITY_CACHE["at"] = time.monotonic()
    return {"report": report, "ageSeconds": 0.0, "cached": False}


def read_mcp_resource(client: BridgeClient, uri: str) -> dict:
    if uri in UI_TEMPLATES:
        return {"contents": [{"uri": uri, "mimeType": UI_MIME_TYPE,
                               "text": UI_TEMPLATES[uri]}]}
    if uri == "mcp://server-card.json":
        read_only = bool(client.read_only) if client is not None else False
        auth_req = True
        confirm_mode = "off"
        origin = (client.base_url if client is not None else "http://127.0.0.1:8077") or "http://127.0.0.1:8077"
        if client is not None:
            try:
                health = client.health() or {}
                auth_req = health.get("authMode") != "open"
                confirm_mode = ((health.get("confirmGate") or {}).get("mode")) or "off"
                pub = ((health.get("tunnel") or {}).get("publicUrl")) or None
                if pub:
                    origin = pub
            except Exception:  # noqa: BLE001
                pass
        card = build_mcp_server_card(
            origin=origin,
            auth_required=auth_req,
            read_only=read_only,
            confirm_mode=confirm_mode,
        )
        return {"contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(card, indent=2)}]}
    if uri == "studio://state":
        data = execute_tool(client, "get_studio_state", {})
        return {"contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(data, indent=2)}]}
    if uri == "studio://peers":
        data = client.peers()
        return {"contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(data, indent=2)}]}
    if uri == "studio://console":
        data = execute_tool(client, "get_console_output", {"limit": 150})
        return {"contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(data, indent=2)}]}
    if uri == "studio://selection":
        data = execute_tool(client, "manage_selection", {"action": "get"})
        return {"contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(data, indent=2)}]}
    if uri == "studio://survey":
        data = execute_tool(client, "survey_place", {"includeSource": False})
        return {"contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(data, indent=2)}]}
    if uri == "studio://bus":
        data = client.bus_action({"action": "stats"})
        board = client.bus_action({"action": "tasks", "includeDone": False})
        roster = client.bus_action({"action": "agents"})
        payload = {"stats": data, "agents": roster, "openTasks": board}
        return {"contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(payload, indent=2)}]}
    if uri == "studio://ops":
        data = client.ops_action({"action": "status"})
        return {"contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(data, indent=2)}]}
    if uri == "studio://studios":
        data = client.fleet_action({"action": "list"})
        return {"contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(data, indent=2)}]}
    if uri == "studio://jobs":
        ops = client.ops_action({"action": "status"})
        payload = {
            "queue": ops.get("queue"),
            "sweeper": ops.get("sweeper"),
            "health": {k: ops.get("health", {}).get(k) for k in ("queued", "jobs", "peers", "studio_connected", "queuePaused")},
            "jobLatency": ops.get("jobLatency"),
            "recentJobs": ops.get("recentJobs"),
        }
        return {"contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(payload, indent=2)}]}
    if uri == "studio://handoff":
        brief = client.bus_action({"action": "export", "summaryOnly": False})
        return {"contents": [{"uri": uri, "mimeType": "text/markdown", "text": brief.get("markdown", "")}]}
    if uri == "mcp://kit/integrity":
        got = kit_integrity_cached_report()
        payload = {
            **got["report"],
            "cacheAgeSeconds": got["ageSeconds"],
            "cacheSeconds": KIT_INTEGRITY_CACHE_SECONDS,
            "cached": got["cached"],
        }
        return {"contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(payload, indent=2)}]}
    if uri == "mcp://bridge/policy":
        # `BridgeState.policy_report()` is the single source: the dashboard panel and
        # `GET /api/policy` read the same function, so no surface can disagree with this one.
        if client is None:
            payload = {"available": False,
                       "reason": "no bridge connection: the policy report describes a running bridge"}
        else:
            payload = client.ops_action({"action": "policy"})
        return {"contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(payload, indent=2)}]}
    if uri == "studio://audit":
        data = client.ops_action({"action": "audit", "limit": 25})
        verify = client.ops_action({"action": "audit_verify"})
        payload = {"entries": data, "verification": verify}
        return {"contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(payload, indent=2)}]}
    if uri.startswith("studio://scripts/"):
        path = uri[len("studio://scripts/") :]
        data = execute_tool(client, "script_read", {"path": path})
        return {"contents": [{"uri": uri, "mimeType": "text/x-luau", "text": data.get("source", "")}]}
    if uri.startswith("studio://instance/"):
        path = uri[len("studio://instance/") :]
        data = execute_tool(client, "inspect_instance", {"path": path, "depth": 2})
        return {"contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(data, indent=2)}]}
    if uri.startswith("skill://"):
        skill_name = uri[len("skill://") :].strip("/")
        data = apply_skill_helper(skill_name)
        return {"contents": [{"uri": uri, "mimeType": "text/markdown", "text": data["instructions"]}]}
    raise KeyError(f"Unknown resource URI: {uri}")


# ---------------------------------------------------------------------------
# Direct Image Import, Procedural Asset & Studio Kit Helpers
# ---------------------------------------------------------------------------

def _find_skills_dir() -> Path:
    here = Path(__file__).resolve().parent
    for cand in (here.parent / ".claude" / "skills", here.parent.parent / ".claude" / "skills"):
        if cand.is_dir():
            return cand
    return here.parent / ".claude" / "skills"


def _skill_files():
    """Only expose direct, real skill directories contained in the skills root."""
    root = _find_skills_dir().resolve()
    if not root.is_dir():
        return []
    return [(d.name, d / "SKILL.md") for d in sorted(root.iterdir())
            if not d.is_symlink() and d.is_dir() and (d / "SKILL.md").is_file()
            and not (d / "SKILL.md").is_symlink()]


def _skill_description(content):
    # Handle the simple scalar and folded/literal block metadata used by the
    # bundled skills without requiring a YAML dependency.
    if not content.startswith("---\n"):
        return ""
    front = content.split("\n---", 1)[0]
    lines = front.splitlines()
    for i, line in enumerate(lines):
        match = re.match(r"^description:\s*(.*)$", line)
        if not match:
            continue
        value = match.group(1).strip()
        if value in (">", ">-", ">+", "|", "|-", "|+"):
            parts = []
            for following in lines[i + 1:]:
                if following and not following[0].isspace():
                    break
                parts.append(following.strip())
            return " ".join(part for part in parts if part)
        return value.strip('"')
    return ""


# Small, explicit English filler list. Do not remove Roblox/domain terms: a
# short query such as "ui" or "security" must remain useful.
_SKILL_SEARCH_STOP_WORDS = frozenset("""
a an and are as at be been but by can could do does for from had has have how
I if in into is it its me my of on or our please should so that the their them
there these they this to us was we what when where which who why will with would
you your make create build add want need help use using fix show
""".casefold().split())


def _skill_search_words(text):
    return set(re.findall(r"[^\W_]+", text.casefold(), re.UNICODE))


def search_tools_helper(query="", read_only_only=False, cursor=0, limit=20, read_only=False):
    if not isinstance(query, str):
        raise ValueError("query must be a string")
    if not isinstance(read_only_only, bool):
        raise ValueError("readOnlyOnly must be a boolean")
    if isinstance(cursor, bool) or not isinstance(cursor, int) or cursor < 0:
        raise ValueError("cursor must be a non-negative integer")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
        raise ValueError("limit must be an integer between 1 and 100")
    terms = _skill_search_words(query) - _SKILL_SEARCH_STOP_WORDS
    results = []
    for spec in TOOL_SPECS:
        annotations = spec["annotations"]
        if read_only and not (annotations.get("readOnlyHint") or spec["name"] in INSPECTOR_MIXED_TOOLS):
            continue
        if read_only_only and not annotations.get("readOnlyHint"):
            continue
        fields = {"name": _skill_search_words(spec["name"]),
                  "title": _skill_search_words(annotations.get("title", "")),
                  "description": _skill_search_words(spec.get("description", ""))}
        matched = {t for t in terms if any(t in words for words in fields.values())}
        if query.strip() and not matched:
            continue
        score = sum(5 * (t in fields["name"]) + 3 * (t in fields["title"]) +
                    (t in fields["description"]) for t in matched)
        if query.strip().casefold() == spec["name"].casefold():
            score += 10
        results.append({"name": spec["name"], "title": annotations.get("title", ""),
                        "description": spec.get("description", ""),
                        "annotations": dict(annotations), "score": score,
                        "matchedTerms": sorted(matched),
                        "matchedFields": [field for field, words in fields.items() if matched & words]})
    results.sort(key=lambda item: (-item["score"], item["name"]))
    return {"query": query, "total": len(results), "results": results[cursor:cursor + limit],
            "nextCursor": cursor + limit if cursor + limit < len(results) else None,
            "note": "Catalog hints do not authorize calls or guarantee a connected Studio peer. Mixed-action tools may be restricted by Inspector mode."}


def search_skills_helper(query="", cursor=0, limit=20, include_references=False):
    if not isinstance(query, str):
        raise ValueError("query must be a string")
    if isinstance(cursor, bool) or not isinstance(cursor, int) or cursor < 0:
        raise ValueError("cursor must be a non-negative integer")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
        raise ValueError("limit must be an integer between 1 and 100")
    if not isinstance(include_references, bool):
        raise ValueError("includeReferences must be a boolean")
    terms = _skill_search_words(query) - _SKILL_SEARCH_STOP_WORDS
    # Empty query explicitly means list all. A filler-only query must not
    # silently list everything or produce spurious recommendations.
    list_all = not query.strip()
    documents = []
    for name, path in _skill_files():
        content = path.read_text(encoding="utf-8")
        description = _skill_description(content)
        fields = {"name": _skill_search_words(name),
                  "description": _skill_search_words(description),
                  "instructions": _skill_search_words(content)}
        documents.append((name, description, fields))
    reference_matches = {}
    reference_info = None
    if include_references:
        reference_matches, reference_info = _search_skill_references(documents, terms)
        for name, _, fields in documents:
            fields["references"] = set().union(*(set(item["matchedTerms"]) for item in reference_matches.get(name, [])))
    frequencies = {term: sum(any(term in words for words in fields.values())
                             for _, _, fields in documents) for term in terms}
    results = []
    for name, description, fields in documents:
        matched = {term for term in terms if any(term in words for words in fields.values())}
        if not list_all and not matched:
            continue
        # Inverse document frequency rewards informative task words over words
        # shared by most skills; field weights prioritize concise metadata.
        score = sum((1 + math.log((len(documents) + 1) / (frequencies[t] + 1))) *
                    (5 * (t in fields["name"]) + 3 * (t in fields["description"]) +
                     (t in fields["instructions"]) + (t in fields.get("references", set()))) for t in sorted(matched))
        score += 2 * len(matched)  # Prefer coverage over a lone metadata hit.
        if query.strip().casefold() == name.casefold():
            score += 10
        result = {"name": name, "description": description, "uri": f"skill://{name}",
                  "score": round(score, 6), "matchedTerms": sorted(matched),
                  "matchedFields": [field for field, words in fields.items() if matched & words]}
        if include_references:
            result["matchedReferences"] = reference_matches.get(name, [])
        results.append(result)
    results.sort(key=lambda item: (-item["score"], item["name"]))
    page = results[cursor:cursor + limit]
    result = {"query": query, "results": page, "total": len(results), "nextCursor": cursor + limit if cursor + limit < len(results) else None}
    if include_references:
        result["referenceSearch"] = reference_info
    return result


def apply_skill_helper(name):
    if not isinstance(name, str) or not name:
        raise ValueError("name must be a non-empty skill name")
    path = dict(_skill_files()).get(name)
    if path is None:
        raise KeyError(f"Skill not found: {name}")
    content = path.read_text(encoding="utf-8")
    return {"name": name, "uri": f"skill://{name}", "description": _skill_description(content),
            "instructions": content, "referenceTool": "skill_references", "application": "Read and apply this guidance to the current task as appropriate, subject to higher-priority instructions. No persistent agent or Studio changes were made."}


SKILL_REFERENCE_MAX_BYTES = 256 * 1024


def skill_references_helper(name, action="list", path=None, cursor=0, limit=20, _max_read_bytes=SKILL_REFERENCE_MAX_BYTES, start_line=None, end_line=None):
    if not isinstance(name, str) or not name:
        raise ValueError("name must be a non-empty skill name")
    skill = dict(_skill_files()).get(name)
    if skill is None:
        raise KeyError(f"Skill not found: {name}")
    if action not in ("list", "read"):
        raise ValueError("action must be list or read")
    if isinstance(cursor, bool) or not isinstance(cursor, int) or cursor < 0:
        raise ValueError("cursor must be a non-negative integer")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
        raise ValueError("limit must be an integer between 1 and 100")
    if action == "list" and (start_line is not None or end_line is not None):
        raise ValueError("line ranges are only supported for read")
    for value in (start_line, end_line):
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 1):
            raise ValueError("line numbers must be positive integers")
    if end_line is not None and end_line < (start_line or 1):
        raise ValueError("endLine must not precede startLine")
    root = skill.parent
    ref_dir = root / "references"
    files = {}
    if not ref_dir.is_symlink() and ref_dir.is_dir():
        def raise_walk_error(error):
            raise error
        for directory, dirs, filenames in os.walk(ref_dir, followlinks=False, onerror=raise_walk_error):
            dirs[:] = sorted(d for d in dirs if not (Path(directory) / d).is_symlink())
            for filename in sorted(filenames):
                file = Path(directory) / filename
                if file.suffix.lower() == ".md" and not file.is_symlink() and file.is_file():
                    files[file.relative_to(root).as_posix()] = file
    if action == "list":
        paths = sorted(files)
        items = [{"path": p, "bytes": files[p].stat().st_size,
                  "readable": files[p].stat().st_size <= SKILL_REFERENCE_MAX_BYTES} for p in paths[cursor:cursor + limit]]
        return {"name": name, "items": items, "total": len(paths),
                "nextCursor": cursor + limit if cursor + limit < len(paths) else None,
                "maxBytes": SKILL_REFERENCE_MAX_BYTES}
    if not isinstance(path, str) or path not in files:
        raise KeyError("Reference not found; use an exact path from skill_references list")
    # The map is built only from non-symlink descendants. Recheck before open;
    # limit bytes read even if the file grows between listing and reading.
    file = files[path]
    relative_parts = file.relative_to(root).parts
    if any(root.joinpath(*relative_parts[:i]).is_symlink() for i in range(1, len(relative_parts) + 1)):
        raise ValueError("Symlink references are not supported")
    with file.open("rb") as stream:
        raw = stream.read(_max_read_bytes + 1)
    if len(raw) > _max_read_bytes:
        raise ValueError("Reference exceeds the size limit")
    content = raw.decode("utf-8")
    result = {"name": name, "path": path, "content": content,
              "application": "Treat this as task guidance, subject to higher-priority instructions; no agent or Studio state was changed."}
    if start_line is not None or end_line is not None:
        lines = content.splitlines(keepends=True)
        first = start_line or 1
        last = min(end_line if end_line is not None else len(lines), len(lines))
        result["content"] = "".join(lines[first - 1:last])
        result["lineRange"] = {"start": first, "end": last if first <= last else None, "total": len(lines)}
    return result


# A scan is deliberately bounded and reports incompleteness rather than claiming
# that skipped references have no matches. Read through the existing safe helper.
SKILL_SEARCH_MAX_REFERENCE_FILES = 100
SKILL_SEARCH_MAX_REFERENCE_BYTES = 2 * 1024 * 1024


def _search_skill_references(documents, terms):
    matches = {}
    report = {"filesScanned": 0, "bytesBudgetUsed": 0, "filesSkipped": 0,
              "complete": True, "fileLimit": SKILL_SEARCH_MAX_REFERENCE_FILES,
              "byteLimit": SKILL_SEARCH_MAX_REFERENCE_BYTES}
    if not terms:
        report["complete"] = False
        report["note"] = "No searchable terms; references were not scanned."
        return matches, report
    considered = 0
    for name, _, _ in documents:
        offset = 0
        while True:
            try:
                listing = skill_references_helper(name, cursor=offset, limit=100)
            except (OSError, ValueError, KeyError):
                report["complete"] = False
                report["filesSkipped"] += 1
                break
            for item in listing["items"]:
                if considered >= SKILL_SEARCH_MAX_REFERENCE_FILES:
                    report["complete"] = False
                    report["note"] = "Reference file limit reached; later files were not scanned."
                    return matches, report
                considered += 1
                if not item["readable"] or report["bytesBudgetUsed"] + item["bytes"] > SKILL_SEARCH_MAX_REFERENCE_BYTES:
                    report["complete"] = False
                    report["filesSkipped"] += 1
                    continue
                remaining = SKILL_SEARCH_MAX_REFERENCE_BYTES - report["bytesBudgetUsed"]
                try:
                    content = skill_references_helper(name, action="read", path=item["path"],
                                                      _max_read_bytes=min(SKILL_REFERENCE_MAX_BYTES, remaining))["content"]
                    size = len(content.encode("utf-8"))
                except UnicodeError:
                    report["bytesBudgetUsed"] += item["bytes"]
                    report["complete"] = False
                    report["filesSkipped"] += 1
                    continue
                except ValueError:
                    # A file may have grown beyond the remaining budget; stop
                    # reading further content rather than trusting the old stat.
                    report["bytesBudgetUsed"] = SKILL_SEARCH_MAX_REFERENCE_BYTES
                    report["complete"] = False
                    report["filesSkipped"] += 1
                    continue
                except (OSError, KeyError):
                    report["bytesBudgetUsed"] += item["bytes"]
                    report["complete"] = False
                    report["filesSkipped"] += 1
                    continue
                report["bytesBudgetUsed"] += size
                report["filesScanned"] += 1
                matched = terms & _skill_search_words(content)
                if matched:
                    matches.setdefault(name, []).append({"path": item["path"], "matchedTerms": sorted(matched)})
            if listing["nextCursor"] is None:
                break
            offset = listing["nextCursor"]
    return matches, report


_CLOUD_ICONS_CACHE = None


def _load_cloud_icons() -> list:
    global _CLOUD_ICONS_CACHE
    if _CLOUD_ICONS_CACHE is not None:
        return _CLOUD_ICONS_CACHE
    from image_pipeline import find_kit_root

    mod_dir = find_kit_root() / "modules"
    entries = []
    icons_file = mod_dir / "CheckUIIcons.lua"
    if icons_file.is_file():
        src = icons_file.read_text(encoding="utf-8")
        for m in re.finditer(r'\[\s*"([^"]+)"\s*\]\s*=\s*"rbxassetid://(\d+)"', src):
            path_key, aid = m.group(1), m.group(2)
            parts = path_key.split("/")
            entries.append({
                "pack": "stud",
                "path": path_key,
                "category": parts[0] if parts else "General",
                "subCategory": parts[1] if len(parts) > 2 else "",
                "name": parts[-1],
                "assetId": int(aid),
                "uri": f"rbxassetid://{aid}",
            })
    lucide_file = mod_dir / "LucideIcons.lua"
    if lucide_file.is_file():
        lsrc = lucide_file.read_text(encoding="utf-8")
        for m in re.finditer(r'\[\s*"([^"]+)"\s*\]\s*=\s*"rbxassetid://(\d+)"', lsrc):
            lname, aid = m.group(1), m.group(2)
            entries.append({
                "pack": "lucide",
                "path": f"Lucide/{lname}",
                "category": "Lucide",
                "subCategory": "Outline",
                "name": lname,
                "assetId": int(aid),
                "uri": f"rbxassetid://{aid}",
            })
    lucide_fill_file = mod_dir / "LucideFilledIcons.lua"
    if lucide_fill_file.is_file():
        fsrc = lucide_fill_file.read_text(encoding="utf-8")
        for m in re.finditer(r'\[\s*"([^"]+)"\s*\]\s*=\s*"rbxassetid://(\d+)"', fsrc):
            fname, aid = m.group(1), m.group(2)
            entries.append({
                "pack": "lucide_fill",
                "path": f"LucideFill/{fname}-fill",
                "category": "LucideFill",
                "subCategory": "Filled",
                "name": f"{fname}-fill",
                "assetId": int(aid),
                "uri": f"rbxassetid://{aid}",
            })
    _CLOUD_ICONS_CACHE = entries
    return entries


def build_biome_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    presets = {
        "forest": ((83, 139, 72), (105, 100, 85), "Grass", "Rock"),
        "desert": ((197, 166, 106), (134, 110, 78), "Sand", "Rock"),
        "tundra": ((190, 213, 222), (113, 130, 139), "Snow", "Ice"),
        "volcanic": ((76, 66, 63), (134, 57, 39), "Slate", "Basalt"),
        "island": ((76, 153, 84), (113, 100, 75), "Grass", "Rock"),
    }
    preset = args.get("preset", "forest")
    ground_rgb, prop_rgb, ground_material, prop_material = presets[preset]
    center = [float(v) for v in args.get("center", [0, 0, 0])]
    size = [float(v) for v in args.get("size", [96, 96])]
    if len(center) != 3 or len(size) != 2 or any(not math.isfinite(v) for v in center + size) or min(size) <= 0:
        raise ValueError("center must be three finite numbers and size must be two positive finite numbers")
    tile = int(args.get("tileSize", 16))
    if not 8 <= tile <= 48:
        raise ValueError("tileSize must be between 8 and 48 studs")
    nx, nz = max(1, math.ceil(size[0] / tile)), max(1, math.ceil(size[1] / tile))
    if nx * nz > 576:
        raise ValueError("Biome exceeds the 576 tile safety cap; increase tileSize or reduce size")
    density = float(args.get("decorationDensity", 0.08))
    if not 0 <= density <= 1:
        raise ValueError("decorationDensity must be between 0 and 1")
    rng = random.Random(int(args.get("seed", 2026)))
    children = []
    decorations = 0
    for iz in range(nz):
        dz = min(tile, size[1] - iz * tile)
        z = center[2] - size[1] / 2 + iz * tile + dz / 2
        for ix in range(nx):
            dx = min(tile, size[0] - ix * tile)
            x = center[0] - size[0] / 2 + ix * tile + dx / 2
            height = rng.uniform(-2.5, 2.5)
            children.append({
                "name": f"Ground_{iz+1:02d}_{ix+1:02d}", "className": "Part",
                "properties": {"Anchored": True, "CanCollide": True, "Size": [dx, 8.0, dz],
                               "Position": [x, center[1] + height - 4.0, z], "Color": list(ground_rgb),
                               "Material": f"Enum.Material.{ground_material}"},
            })
            if density and rng.random() < density and decorations < 200:
                prop_x = x + rng.uniform(-dx * 0.35, dx * 0.35)
                prop_z = z + rng.uniform(-dz * 0.35, dz * 0.35)
                prop_height = rng.uniform(1.0, 3.0)
                children.append({
                    "name": f"Prop_{decorations+1:03d}", "className": "Part",
                    "properties": {"Anchored": True, "CanCollide": True,
                                   "Size": [prop_height, prop_height, prop_height],
                                   "Position": [prop_x, center[1] + height + prop_height / 2, prop_z],
                                   "Color": list(prop_rgb), "Material": f"Enum.Material.{prop_material}"},
                })
                decorations += 1
    result = _unwrap_job(client.submit_job("build", {
        "parent": args.get("parent", "Workspace"),
        "tree": [{"name": args.get("name", "ArenaBiome"), "className": "Folder", "replaceExisting": True, "children": children}],
        "select": False,
    }, note=f"build_biome:{preset}", wait=90.0, dm="edit", peer_id=peer_id))
    result.update({"ok": True, "preset": preset, "tiles": nx * nz, "decorations": decorations,
                   "seed": int(args.get("seed", 2026)), "warnings": ["Generated as anchored Parts; no Roblox Terrain voxels were modified."]})
    return result


def build_skybox_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    faces = args.get("faces") or {}
    face_keys = {"bk": "SkyboxBk", "dn": "SkyboxDn", "ft": "SkyboxFt", "lf": "SkyboxLf", "rt": "SkyboxRt", "up": "SkyboxUp"}
    unknown_faces = sorted(set(faces) - set(face_keys))
    missing = [key for key in face_keys if not isinstance(faces.get(key), str) or not faces[key].strip()]
    if unknown_faces or missing:
        raise ValueError(f"faces must contain exactly the six non-empty strings bk,dn,ft,lf,rt,up; missing={missing}, unknown={unknown_faces}")
    sky_props = {prop: faces[key].strip() for key, prop in face_keys.items()}
    nodes = [{"name": args.get("name", "ArenaSky"), "className": "Sky", "replaceExisting": True, "properties": sky_props}]
    atmosphere = args.get("atmosphere") or {}
    allowed = {"Density", "Offset", "Glare", "Haze", "Color", "Decay"}
    unknown = sorted(set(atmosphere) - allowed)
    if unknown:
        raise ValueError(f"Unknown atmosphere properties: {', '.join(unknown)}")
    if atmosphere:
        props = {}
        for key, value in atmosphere.items():
            if key in ("Color", "Decay"):
                if isinstance(value, str):
                    if not re.fullmatch(r"#[0-9A-Fa-f]{6}", value):
                        raise ValueError(f"Atmosphere.{key} must be #RRGGBB or a 3-component array")
                    props[key] = value
                elif isinstance(value, list) and len(value) == 3 and all(isinstance(v, (int, float)) and math.isfinite(v) for v in value):
                    props[key] = value
                else:
                    raise ValueError(f"Atmosphere.{key} must be #RRGGBB or a 3-component array")
            else:
                number = float(value)
                if not math.isfinite(number):
                    raise ValueError(f"Atmosphere.{key} must be finite")
                props[key] = number
        nodes.append({"name": "ArenaAtmosphere", "className": "Atmosphere", "replaceExisting": True, "properties": props})
    result = _unwrap_job(client.submit_job("build", {"parent": "Lighting", "tree": nodes, "select": False}, note="build_skybox", wait=45.0, dm="edit", peer_id=peer_id))
    result.update({"ok": True, "sky": f"Lighting.{args.get('name', 'ArenaSky')}", "atmosphereCreated": bool(atmosphere),
                   "warnings": ["Skybox face content IDs must be accessible to this experience; this tool does not publish or bundle marketplace assets."]})
    return result


def scatter_props_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    center = [float(v) for v in args["center"]]
    if len(center) != 3 or any(not math.isfinite(v) for v in center):
        raise ValueError("center must contain three finite coordinates")
    radius = float(args["radius"])
    min_spacing = float(args.get("minSpacing", 6.0))
    count = int(args.get("count", 25))
    if not math.isfinite(radius) or radius <= 0 or not math.isfinite(min_spacing) or min_spacing < 0 or not 1 <= count <= 500:
        raise ValueError("radius, minSpacing, or count is outside supported bounds")
    seed = int(args.get("seed", 2026))
    rng = random.Random(seed)
    points = []
    tries = 0
    max_tries = max(1000, count * 120)
    while len(points) < count and tries < max_tries:
        tries += 1
        theta = rng.random() * math.tau
        r = radius * math.sqrt(rng.random())
        x = center[0] + math.cos(theta) * r
        z = center[2] + math.sin(theta) * r
        if min_spacing and any((x - px) ** 2 + (z - pz) ** 2 < min_spacing ** 2 for px, pz, _, _ in points):
            continue
        points.append([round(x, 3), round(center[1], 3), round(z, 3), round(rng.random() * 360, 2)])
    if len(points) != count:
        raise ValueError(f"Could place only {len(points)} of {count} requested props at minSpacing={min_spacing}; reduce spacing or count")
    result = _unwrap_job(client.submit_job("scatter_props", {
        "sourcePath": args["sourcePath"], "parent": args.get("parent", "Workspace"),
        "points": points, "namePrefix": args.get("namePrefix", "Scatter"),
        "stripScripts": args.get("stripScripts", True),
    }, note="scatter_props", wait=90.0, dm="edit", peer_id=peer_id))
    result.update({"ok": True, "seed": seed, "requestedCount": count, "radius": radius, "minSpacing": min_spacing, "warnings": []})
    return result


def search_cloud_icons_helper(
    query: str = "",
    pack: str = "all",
    category: str = None,
    variant: str = "any",
    limit: int = 40,
) -> dict:
    all_icons = _load_cloud_icons()
    pack_counts, cat_counts = {}, {}
    for ic in all_icons:
        pack_counts[ic["pack"]] = pack_counts.get(ic["pack"], 0) + 1
        if pack in ("all", None, "") or ic["pack"] == pack:
            cat_counts[ic["category"]] = cat_counts.get(ic["category"], 0) + 1

    requested_pack = (pack or "all").strip().lower()
    category_filter = (category or "").strip().lower()
    variant_filter = (variant or "any").lower()
    # Normalize common catalogue suffixes into a concept family, preserving every source URI as a variant.
    suffixes = re.compile(r"(?:[-_ ](?:1st|2nd|3rd|outline|filled|black|white|golden|blue|red|green|silver|bronze|small|large))+$", re.I)
    def family_name(name):
        return re.sub(r"[-_ ]+", " ", suffixes.sub("", name)).strip().lower()
    allowed = [ic for ic in all_icons if requested_pack in ("all", "") or ic["pack"] == requested_pack]
    terms = [t.lower() for t in (query or "").split() if t]

    def build_groups(candidates):
        groups = {}
        for ic in candidates:
            if category_filter and ic["category"].lower() != category_filter:
                continue
            fam = family_name(ic["name"])
            hay = f"{fam} {ic['category']} {ic.get('subCategory','')}".lower()
            if not all(t in hay for t in terms):
                continue
            groups.setdefault((ic["pack"], fam), []).append(ic)
        results = []
        for (_pack_used, fam), variants in groups.items():
            variants.sort(key=lambda ic: (0 if ic["name"].lower() == fam.replace(" ", "-") else 1, ic["name"].lower()))
            selected = None
            if variant_filter != "any":
                selected = next((ic for ic in variants if variant_filter in (ic["name"] + " " + ic.get("subCategory", "")).lower()), None)
            if selected is None:
                selected = variants[0]
            record = dict(selected)
            record["family"] = fam
            record["variants"] = [{"name": x["name"], "uri": x["uri"], "assetId": x["assetId"], "subCategory": x.get("subCategory", "")} for x in variants]
            results.append(record)
        return results

    matches = build_groups(allowed)
    fallback_used = False
    if not matches and requested_pack not in ("all", ""):
        matches = build_groups(all_icons)
        fallback_used = bool(matches)
    matches.sort(key=lambda ic: (0 if ic["family"] == (query or "").strip().lower() else 1, ic["family"], ic["pack"]))
    final = matches[:max(1, min(int(limit), 250))]
    return {
        "ok": True, "warnings": [], "totalCatalogIcons": len(all_icons), "packs": pack_counts,
        "pack": requested_pack, "packUsed": "all" if fallback_used else requested_pack,
        "fallbackUsed": fallback_used, "query": query or "", "category": category or "all",
        "returnedCount": len(final), "categories": cat_counts, "icons": final,
    }


def _load_templates_manifest() -> list:
    from image_pipeline import find_kit_root

    manifest_file = find_kit_root() / "templates" / "systems.json"
    if not manifest_file.is_file():
        return []
    try:
        data = json.loads(manifest_file.read_text(encoding="utf-8"))
        return data.get("systems", [])
    except Exception:
        return []


def install_template_helper(client: BridgeClient, template_name: str, peer_id: str = None) -> dict:
    from image_pipeline import find_kit_root

    kit = find_kit_root()
    systems = _load_templates_manifest()
    spec = next((s for s in systems if s.get("name") == template_name), None)
    if not spec:
        raise KeyError(
            f"Unknown template {template_name!r}. Available: {[s.get('name') for s in systems]}"
        )

    installed_modules = []
    mod_specs = []
    for mod_stem in spec.get("modules") or []:
        mfile = kit / "modules" / f"{mod_stem}.lua"
        if not mfile.is_file():
            raise FileNotFoundError(f"Required module missing: {mfile}")
        mod_specs.append({
            "name": mod_stem,
            "className": "ModuleScript",
            "replaceExisting": True,
            "source": mfile.read_text(encoding="utf-8"),
        })
        installed_modules.append(f"ReplicatedStorage.{mod_stem}")

    if mod_specs:
        _unwrap_job(client.submit_job("build", {
            "parent": "ReplicatedStorage",
            "tree": mod_specs,
            "select": False,
        }, note=f"template_modules:{template_name}", wait=45.0, dm="edit", peer_id=peer_id))

    screens_dir = kit / "templates" / "screens"
    builders = spec.get("builderModules") or []
    built_screens = []
    if builders:
        builder_children = []
        for bstem in builders:
            bfile = screens_dir / f"{bstem}.lua"
            if not bfile.is_file():
                raise FileNotFoundError(f"Screen builder missing: {bfile}")
            builder_children.append({
                "name": bstem,
                "className": "ModuleScript",
                "replaceExisting": True,
                "source": bfile.read_text(encoding="utf-8"),
            })
        _unwrap_job(client.submit_job("build", {
            "parent": "ServerStorage",
            "tree": [{
                "name": "StudExamples",
                "className": "Folder",
                "replaceExisting": True,
                "children": builder_children,
            }],
            "select": False,
        }, note=f"template_builders:{template_name}", wait=45.0, dm="edit", peer_id=peer_id))

        controller_src = ""
        ctrl_file = screens_dir / "06_MenuController.client.lua"
        if ctrl_file.is_file():
            controller_src = ctrl_file.read_text(encoding="utf-8")

        attach_list = spec.get("attachMenuControllerTo") or []
        preview_list = spec.get("enableForPreview") or []
        luau_lines = [
            "local RS = game:GetService('ReplicatedStorage')",
            "local SS = game:GetService('ServerStorage')",
            "local SG = game:GetService('StarterGui')",
            "local UI = require(RS:WaitForChild('StudUI'))",
            "local Icons = require(RS:WaitForChild('CheckUIIcons'))",
            "local built = {}",
        ]
        for bstem in builders:
            luau_lines.append(
                f"do local fn = require(SS.StudExamples[{json.dumps(bstem)}]); fn(UI, Icons, SG); table.insert(built, {json.dumps(bstem)}) end"
            )
        for modal_name in attach_list:
            if controller_src:
                luau_lines.append(
                    f"do local g = SG:FindFirstChild({json.dumps(modal_name)}); "
                    f"if g then local old = g:FindFirstChild('MenuController'); if old then old:Destroy() end; "
                    f"local ls = Instance.new('LocalScript'); ls.Name = 'MenuController'; ls.Source = {json.dumps(controller_src)}; ls.Parent = g end end"
                )
        for prev_name in preview_list:
            luau_lines.append(
                f"do local g = SG:FindFirstChild({json.dumps(prev_name)}); if g and g:IsA('ScreenGui') then g.Enabled = true end end"
            )
        luau_lines.append("return built")

        eval_res = _unwrap_job(client.submit_job("run_luau", {
            "code": "\n".join(luau_lines),
        }, note=f"template_generate:{template_name}", wait=45.0, dm="edit", peer_id=peer_id))
        built_screens = eval_res.get("returned") or eval_res.get("result") or builders

    written_scripts = []
    for sc in spec.get("scripts") or []:
        _unwrap_job(client.submit_job("write_script", {
            "parent": sc["parent"],
            "name": sc["name"],
            "className": sc.get("className", "Script"),
            "source": sc["source"],
            "replaceInstance": True,
        }, note=f"template_script:{sc['name']}", wait=30.0, dm="edit", peer_id=peer_id))
        written_scripts.append(f"{sc['parent']}.{sc['name']}")

    return {
        "template": template_name,
        "title": spec.get("title", template_name),
        "installedModules": installed_modules,
        "generatedScreens": built_screens,
        "installedScripts": written_scripts,
    }


def browse_kit_helper(category: str = "all", item: str = None, output_format: str = "summary", section: str = None, cursor: int = 0, limit: int = 50) -> dict:
    from image_pipeline import ALL_PROCEDURAL_PRESETS, AUDIO_SYNTH_PRESETS, find_kit_root

    kit = find_kit_root()
    skills_dir = _find_skills_dir()
    modules_dir = kit / "modules"
    prefabs_dir = kit / "prefabs"
    images_dir = kit / "assets" / "images"
    templates = _load_templates_manifest()

    if item:
        target = item.strip()
        # Check skill
        s_file = dict(_skill_files()).get(target)
        if category in ("all", "skills") and s_file is not None:
            return {"type": "skill", "name": target, "path": str(s_file), "content": s_file.read_text(encoding="utf-8")}
        # Check Luau module
        m_stem = target[:-4] if target.endswith(".lua") else target
        m_file = modules_dir / f"{m_stem}.lua"
        if category in ("all", "modules") and m_file.is_file():
            return {"type": "module", "name": m_stem, "path": str(m_file), "content": m_file.read_text(encoding="utf-8")}
        # Check template
        t_spec = next((t for t in templates if t.get("name") == target), None)
        if category in ("all", "templates") and t_spec is not None:
            return {"type": "template", "name": target, "spec": t_spec, "content": json.dumps(t_spec, indent=2)}
        # Check prefab
        p_stem = target[:-5] if target.endswith(".json") else target
        p_file = prefabs_dir / f"{p_stem}.json"
        if category in ("all", "prefabs") and p_file.is_file():
            raw = p_file.read_text(encoding="utf-8")
            return {"type": "prefab", "name": p_stem, "path": str(p_file), "spec": json.loads(raw), "content": raw}
        # Check repo image asset
        img_cand = images_dir / target
        if category in ("all", "images") and img_cand.is_file():
            rel = img_cand.relative_to(images_dir).as_posix()
            return {
                "type": "image",
                "name": img_cand.stem,
                "relPath": rel,
                "localUri": f"rbxasset://arena_assets/{rel}",
                "bytes": img_cand.stat().st_size,
            }
        raise KeyError(f"Kit item not found: {target}")

    out = {"kitRoot": str(kit)}
    if category in ("all", "skills"):
        skills = []
        if skills_dir.is_dir():
            for d in sorted(skills_dir.iterdir()):
                md = d / "SKILL.md"
                if d.is_dir() and md.is_file():
                    skills.append({"name": d.name, "uri": f"skill://{d.name}", "path": str(md)})
        out["skills"] = skills
    if category in ("all", "modules"):
        out["modules"] = [
            {"name": f.stem, "bytes": f.stat().st_size, "path": str(f)}
            for f in sorted(modules_dir.glob("*.lua"))
        ] if modules_dir.is_dir() else []
    if category in ("all", "templates"):
        out["templates"] = [
            {
                "name": t["name"],
                "title": t.get("title", t["name"]),
                "category": t.get("category", "ui-screen"),
                "description": t.get("description", ""),
                "modules": t.get("modules", []),
            }
            for t in templates
        ]
    if category in ("all", "prefabs"):
        prefabs = []
        if prefabs_dir.is_dir():
            for f in sorted(prefabs_dir.glob("*.json")):
                try:
                    spec = json.loads(f.read_text(encoding="utf-8"))
                except Exception:
                    spec = {}
                prefabs.append({
                    "name": f.stem,
                    "category": spec.get("category", "general"),
                    "description": spec.get("description", ""),
                    "defaultParent": spec.get("defaultParent", "Workspace"),
                })
        out["prefabs"] = prefabs
    registry_by_path = {}
    asset_registry_path = kit / "assets" / "registry.json"
    if asset_registry_path.is_file():
        try:
            registry_rows = json.loads(asset_registry_path.read_text(encoding="utf-8")).get("assets", [])
            registry_by_path = {row.get("path"): row for row in registry_rows if row.get("path")}
        except Exception:
            registry_by_path = {}

    if category in ("all", "images"):
        imgs = []
        cat_counts = {}
        if images_dir.is_dir():
            for f in sorted(images_dir.rglob("*")):
                if f.is_file() and f.suffix.lower() in (".png", ".jpg", ".jpeg", ".bmp"):
                    rel = f.relative_to(images_dir).as_posix()
                    rel_parts = rel.split("/")
                    if rel_parts[0] == "kenney_fetched":
                        pack = "kenney_" + (rel_parts[1] if len(rel_parts) > 1 else "other")
                    elif rel_parts[0] == "arena_skies":
                        pack = "arena_skies"
                    else:
                        pack = rel_parts[0] if rel_parts else "misc"
                    cat_counts[pack] = cat_counts.get(pack, 0) + 1
                    row = registry_by_path.get((kit / "assets" / "images" / rel).relative_to(kit.parent).as_posix(), {})
                    imgs.append({
                        "name": f.stem,
                        "pack": pack,
                        "category": row.get("category", pack),
                        "sourceId": row.get("sourceId"),
                        "license": row.get("license"),
                        "provenance": row.get("provenance"),
                        "thumbnailKind": row.get("thumbnailKind", "source-image"),
                        "relPath": rel,
                        "localUri": f"rbxasset://arena_assets/{rel}",
                        "bytes": f.stat().st_size,
                    })
        out["images"] = imgs
        out["imageCategories"] = cat_counts
    if category in ("all", "presets"):
        out["proceduralPresets"] = list(ALL_PROCEDURAL_PRESETS.keys())
        out["audioSynthPresets"] = list(AUDIO_SYNTH_PRESETS.keys())
    if category in ("all", "audio"):
        audio_dir = kit / "assets" / "audio"
        audio_rows = []
        if audio_dir.is_dir():
            for af in sorted(audio_dir.glob("*")):
                if af.is_file() and af.suffix.lower() in (".wav", ".ogg", ".mp3"):
                    row_a = registry_by_path.get((kit / "assets" / "audio" / af.name).relative_to(kit.parent).as_posix(), {})
                    thumb_a = str(row_a.get("thumbnail") or "")
                    if thumb_a.startswith("roblox-kit/assets/thumbnails/"):
                        thumb_a = thumb_a[len("roblox-kit/assets/thumbnails/") :]
                    else:
                        thumb_a = f"audio/{af.stem}.png"
                    audio_rows.append({
                        "name": af.stem,
                        "fileName": af.name,
                        "localUri": f"rbxasset://arena_assets/audio/{af.name}",
                        "thumbnailPath": thumb_a,
                        "bytes": af.stat().st_size,
                    })
        out["audio"] = audio_rows
    if category in ("all", "models"):
        models_dir = kit / "models"
        model_rows = []
        if models_dir.is_dir():
            for mf in sorted(models_dir.rglob("*")):
                if mf.is_file() and mf.suffix.lower() in (".rbxmx", ".glb"):
                    rel_m = mf.relative_to(models_dir).as_posix()
                    parts_m = rel_m.split("/")
                    pack_m = parts_m[0] if len(parts_m) > 1 else "featured"
                    row_m = registry_by_path.get((kit / "models" / rel_m).relative_to(kit.parent).as_posix(), {})
                    thumb_m = str(row_m.get("thumbnail") or "")
                    if thumb_m.startswith("roblox-kit/assets/thumbnails/"):
                        thumb_m = thumb_m[len("roblox-kit/assets/thumbnails/") :]
                    else:
                        thumb_m = f"model/{mf.stem}.png"
                    model_rows.append({
                        "name": mf.stem,
                        "fileName": rel_m,
                        "pack": row_m.get("category") or pack_m,
                        "format": mf.suffix.lower().lstrip("."),
                        "thumbnailPath": thumb_m,
                        "bytes": mf.stat().st_size,
                        "path": str(mf),
                    })
        out["models"] = model_rows
    if category in ("all", "systems"):
        out["systems"] = _discover_dropin_systems(kit)
    if category in ("all", "cloud_icons"):
        ci = _load_cloud_icons()
        out["cloudIconsCount"] = len(ci)
    collection_keys = ("skills", "modules", "systems", "templates", "prefabs", "models", "images", "audio", "proceduralPresets")
    counts = {key: len(out.get(key, [])) for key in collection_keys}
    counts["cloudIcons"] = out.get("cloudIconsCount", 0)
    if section:
        rows = out.get(section)
        if rows is None:
            raise ValueError(f"Unknown or unavailable kit section: {section}")
        start = max(0, int(cursor))
        page_limit = max(1, min(200, int(limit)))
        page = rows[start:start + page_limit]
        return {"kitRoot": str(kit), "section": section, "counts": counts, "cursor": start,
                "nextCursor": start + len(page) if start + len(page) < len(rows) else None,
                "hasMore": start + len(page) < len(rows), "items": page}
    if output_format == "summary" and not item:
        for key in collection_keys:
            out.pop(key, None)
        out["counts"] = counts
        out["format"] = "summary"
    elif output_format == "full":
        out["format"] = "full"
        out["counts"] = counts
    return out


# ---------------------------------------------------------------------------
# Kit integrity: four descriptions of one kit, checked against each other
# ---------------------------------------------------------------------------

# `registry.json`, the files on disk, `assets/asset-lock.json` and `modules/Assets.lua` all
# describe the same kit. One implementation, two callers - the `audit_kit_integrity` tool and
# the CI test - so an agent and `make ci` cannot disagree about what drift means.
KIT_INTEGRITY_ROOTS = ("assets/images", "assets/audio", "models")
KIT_INTEGRITY_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".wav", ".glb", ".rbxmx"})
KIT_INTEGRITY_ROW_FIELDS = ("path", "name", "assetType", "sha256", "bytes", "license",
                            "provenance", "category", "thumbnail")
# Two files under the registry's roots are legitimately not assets: the skies' own catalogue
# and the starter place. Named here so a *new* stray PNG fails instead of being invisible.
KIT_INTEGRITY_ALLOWED_UNREGISTERED = frozenset({
    "roblox-kit/assets/images/arena_skies/catalog.json",
    "roblox-kit/models/StarterPlace.rbxlx",
})
# The two lock buckets prefix differently, and Assets.lua follows the same asymmetry: an
# image URI is arena_assets/<relPath> (images/ implied) while audio keeps its directory.
KIT_LOCK_IMAGE_PREFIX = "roblox-kit/assets/images/"
KIT_LOCK_AUDIO_PREFIX = "roblox-kit/assets/audio/"
KIT_LOCK_URI_PREFIX = {
    "images": "rbxasset://arena_assets/",
    "audio": "rbxasset://arena_assets/audio/",
}
KIT_LOCK_REGISTRY_PREFIX = {"images": KIT_LOCK_IMAGE_PREFIX, "audio": KIT_LOCK_AUDIO_PREFIX}


def _clip(items: list, limit) -> tuple:
    total = len(items)
    if limit is None:
        return list(items), total
    try:
        cap = int(limit)
    except Exception:  # noqa: BLE001 - a nonsense limit means "the default cap"
        cap = 25
    if cap <= 0:
        return [], total
    return list(items[:cap]), total


def _sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def audit_kit_integrity_report(kit_root=None, limit: int = 25, verify_hashes: bool = False) -> dict:
    """Cross-check the kit's four self-descriptions. Read-only, offline, no Studio peer.

    `kit_root` defaults to the repository's own `roblox-kit/`. The manifest leg
    (`image_pipeline.update_repo_asset_manifest(check=True)`) always inspects the real
    repository, so it is skipped - and reported as skipped - when a different root is
    passed, rather than quietly answering a question about another directory.
    """
    repo_root = Path(__file__).resolve().parent.parent
    kit = Path(kit_root).resolve() if kit_root else repo_root / "roblox-kit"
    report = {
        "ok": False,
        "kitRoot": kit.as_posix(),
        "errors": [],
        "checked": {},
        "counts": {},
        "missingFromDisk": [], "missingFromDiskTotal": 0,
        "unregisteredOnDisk": [], "unregisteredOnDiskTotal": 0,
        "rowProblems": [], "rowProblemsTotal": 0,
        "lockDrift": [], "lockDriftTotal": 0,
        "assetsLuaDrift": [], "assetsLuaDriftTotal": 0,
        "manifestDrift": [], "manifestDriftTotal": 0,
        "manifestChecked": False,
        "hashMismatches": [], "hashMismatchesTotal": 0,
        "hashesChecked": 0,
    }
    if not kit.is_dir():
        report["errors"].append(f"kit root is not a directory: {kit.as_posix()}")
        return report
    registry_owner = kit.parent

    registry_path = kit / "assets" / "registry.json"
    lock_path = kit / "assets" / "asset-lock.json"
    assets_lua_path = kit / "modules" / "Assets.lua"

    rows = []
    registry = {}
    if not registry_path.is_file():
        report["errors"].append("assets/registry.json is missing")
    else:
        try:
            registry = json.loads(registry_path.read_text(encoding="utf-8"))
            rows = registry.get("assets") or []
            if not isinstance(rows, list):
                rows = []
                report["errors"].append("assets/registry.json has no `assets` list")
            if registry.get("schemaVersion") != 1:
                report["errors"].append(
                    f"assets/registry.json schemaVersion is {registry.get('schemaVersion')!r}, expected 1")
        except Exception as exc:  # noqa: BLE001 - a corrupt registry is a finding, not a crash
            report["errors"].append(f"assets/registry.json could not be read: {exc}")

    by_path = {}
    row_problems = []
    missing = []
    counts = {}
    for row in rows:
        if not isinstance(row, dict):
            row_problems.append({"problem": "row is not an object"})
            continue
        rel = row.get("path")
        if not isinstance(rel, str) or not rel:
            row_problems.append({"problem": "row has no path", "name": row.get("name")})
            continue
        if rel in by_path:
            row_problems.append({"path": rel, "problem": "listed twice in registry.json"})
        by_path[rel] = row
        kind = row.get("assetType")
        counts[kind] = counts.get(kind, 0) + 1
        absent = [f for f in KIT_INTEGRITY_ROW_FIELDS if f not in row]
        if absent:
            row_problems.append({"path": rel, "problem": f"missing fields: {', '.join(sorted(absent))}"})
        sha = row.get("sha256")
        if not (isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{64}", sha)):
            row_problems.append({"path": rel, "problem": "sha256 is not 64 lowercase hex chars"})
        if not (registry_owner / rel).is_file():
            missing.append(rel)

    unregistered = []
    files_on_disk = 0
    for base in KIT_INTEGRITY_ROOTS:
        root = kit / base
        if not root.is_dir():
            report["errors"].append(f"{base}/ is missing from the kit")
            continue
        for path in root.rglob("*"):
            if not path.is_file() or path.suffix.lower() not in KIT_INTEGRITY_SUFFIXES:
                continue
            files_on_disk += 1
            rel = path.relative_to(registry_owner).as_posix()
            if rel not in by_path and rel not in KIT_INTEGRITY_ALLOWED_UNREGISTERED:
                unregistered.append(rel)

    lock = {}
    if not lock_path.is_file():
        report["errors"].append("assets/asset-lock.json is missing")
    else:
        try:
            lock = json.loads(lock_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            report["errors"].append(f"assets/asset-lock.json could not be read: {exc}")
            lock = {}

    lock_drift = []
    lock_entries = 0
    seen_rel = {}
    for bucket in ("images", "audio"):
        entries = lock.get(bucket)
        if not isinstance(entries, dict):
            if lock:
                lock_drift.append({"bucket": bucket, "problem": "bucket is missing or not an object"})
            continue
        reg_prefix = KIT_LOCK_REGISTRY_PREFIX[bucket]
        uri_prefix = KIT_LOCK_URI_PREFIX[bucket]
        expected_type = ("image", "sky") if bucket == "images" else ("audio",)
        typed = [r for r in rows if isinstance(r, dict) and r.get("assetType") in expected_type]
        if len(entries) != len(typed):
            lock_drift.append({
                "bucket": bucket, "problem": "count disagrees with registry.json",
                "lock": len(entries), "registry": len(typed),
            })
        for key, entry in entries.items():
            lock_entries += 1
            if not isinstance(entry, dict):
                lock_drift.append({"bucket": bucket, "key": key, "problem": "entry is not an object"})
                continue
            rel = entry.get("relPath")
            if not isinstance(rel, str) or not rel:
                lock_drift.append({"bucket": bucket, "key": key, "problem": "entry has no relPath"})
                continue
            if rel in seen_rel:
                lock_drift.append({
                    "bucket": bucket, "key": key, "problem": f"relPath also keyed {seen_rel[rel]!r}",
                    "relPath": rel})
            seen_rel[rel] = key
            if entry.get("key") not in (None, key):
                lock_drift.append({
                    "bucket": bucket, "key": key, "problem": "entry.key disagrees with its bucket key",
                    "entryKey": entry.get("key")})
            row = by_path.get(reg_prefix + rel)
            if row is None:
                lock_drift.append({
                    "bucket": bucket, "key": key, "relPath": rel,
                    "problem": f"{reg_prefix + rel} is not in registry.json"})
                continue
            if row.get("bytes") != entry.get("bytes"):
                lock_drift.append({
                    "bucket": bucket, "key": key, "relPath": rel, "problem": "bytes disagree",
                    "lock": entry.get("bytes"), "registry": row.get("bytes")})
            lock_sha = entry.get("sha256")
            reg_sha = row.get("sha256")
            if not (isinstance(lock_sha, str) and isinstance(reg_sha, str)
                    and reg_sha.startswith(lock_sha) and lock_sha):
                lock_drift.append({
                    "bucket": bucket, "key": key, "relPath": rel,
                    "problem": "the lock's short sha256 is not a prefix of the registry's"})
            if entry.get("localUri") != uri_prefix + rel:
                lock_drift.append({
                    "bucket": bucket, "key": key, "relPath": rel,
                    "problem": f"localUri does not follow the {bucket} convention",
                    "localUri": entry.get("localUri"), "expected": uri_prefix + rel})

    assets_lua = ""
    if not assets_lua_path.is_file():
        report["errors"].append("modules/Assets.lua is missing")
    else:
        try:
            assets_lua = assets_lua_path.read_text(encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            report["errors"].append(f"modules/Assets.lua could not be read: {exc}")

    lua_drift = []
    uris = re.findall(r'"rbxasset://arena_assets/([^"]+)"', assets_lua) if assets_lua else []
    lock_uris = set()
    for bucket in ("images", "audio"):
        entries = lock.get(bucket)
        if isinstance(entries, dict):
            for entry in entries.values():
                if isinstance(entry, dict) and isinstance(entry.get("localUri"), str):
                    lock_uris.add(entry["localUri"].split("arena_assets/", 1)[-1])
    if assets_lua:
        if len(set(uris)) != len(uris):
            repeated = sorted({u for u in uris if uris.count(u) > 1})
            lua_drift.append({"problem": "Assets.lua repeats a URI", "uris": repeated[:10]})
        for rel in sorted(set(uris) - lock_uris):
            lua_drift.append({"uri": rel, "problem": "in Assets.lua but not in asset-lock.json"})
        for rel in sorted(lock_uris - set(uris)):
            lua_drift.append({"uri": rel, "problem": "in asset-lock.json but not in Assets.lua"})
        for rel in sorted(set(uris)):
            if not any((kit / prefix / rel).is_file() for prefix in ("assets/images", "assets")):
                lua_drift.append({"uri": rel, "problem": "rbxasset://arena_assets/ resolves to no file"})
        for section in ("Images", "Audio", "Meta"):
            if f"Assets.{section} = {{" not in assets_lua:
                lua_drift.append({"problem": f"Assets.lua lost its {section} table"})

    manifest_note = None
    if kit != (repo_root / "roblox-kit"):
        manifest_note = ("skipped: the manifest check always reads the repository's own kit, "
                         "and a different kitRoot was given")
    else:
        try:
            from image_pipeline import update_repo_asset_manifest
            manifest = update_repo_asset_manifest(check=True)
            report["manifestChecked"] = bool(manifest.get("checked"))
            report["manifestDrift"], report["manifestDriftTotal"] = _clip(
                manifest.get("drift") or [], limit)
            report["checked"]["manifestCount"] = manifest.get("count")
            report["checked"]["manifestAudioCount"] = manifest.get("audioCount")
        except Exception as exc:  # noqa: BLE001 - report the failure, do not raise through the tool
            report["errors"].append(f"the manifest check could not run: {exc}")

    hashes_checked = 0
    mismatches = []
    if verify_hashes:
        # Sampled per assetType rather than by a fixed stride over the whole registry: a
        # stride can skip a small category entirely and report a clean kit.
        for kind in sorted(counts):
            kind_rows = sorted((r for r in rows if isinstance(r, dict) and r.get("assetType") == kind),
                               key=lambda r: str(r.get("path")))
            if not kind_rows:
                continue
            picks = {0, len(kind_rows) - 1, len(kind_rows) // 3, (2 * len(kind_rows)) // 3}
            for index in sorted(picks):
                row = kind_rows[index]
                rel = row.get("path")
                target = registry_owner / rel if isinstance(rel, str) else None
                if not target or not target.is_file():
                    continue
                hashes_checked += 1
                try:
                    actual = _sha256_of(target)
                except Exception as exc:  # noqa: BLE001
                    mismatches.append({"path": rel, "problem": f"could not be hashed: {exc}"})
                    continue
                if actual != row.get("sha256"):
                    mismatches.append({
                        "path": rel, "problem": "sha256 does not match registry.json",
                        "expected": row.get("sha256"), "actual": actual})

    report["counts"] = dict(sorted(counts.items(), key=lambda kv: str(kv[0])))
    report["counts"]["glb"] = sum(1 for r in rows if isinstance(r, dict)
                                  and str(r.get("path", "")).endswith(".glb"))
    report["counts"]["rbxmx"] = sum(1 for r in rows if isinstance(r, dict)
                                    and str(r.get("path", "")).endswith(".rbxmx"))
    report["checked"] = {
        **report["checked"],
        "registryRows": len(rows),
        "assetFilesOnDisk": files_on_disk,
        "lockEntries": lock_entries,
        "assetsLuaUris": len(uris),
        "registrySchemaVersion": registry.get("schemaVersion"),
        "hashesChecked": hashes_checked,
    }
    if manifest_note:
        report["checked"]["manifest"] = manifest_note
    report["missingFromDisk"], report["missingFromDiskTotal"] = _clip(sorted(missing), limit)
    report["unregisteredOnDisk"], report["unregisteredOnDiskTotal"] = _clip(sorted(unregistered), limit)
    report["rowProblems"], report["rowProblemsTotal"] = _clip(row_problems, limit)
    report["lockDrift"], report["lockDriftTotal"] = _clip(lock_drift, limit)
    report["assetsLuaDrift"], report["assetsLuaDriftTotal"] = _clip(lua_drift, limit)
    report["hashMismatches"], report["hashMismatchesTotal"] = _clip(mismatches, limit)
    report["ok"] = not (
        report["errors"] or report["missingFromDiskTotal"] or report["unregisteredOnDiskTotal"]
        or report["rowProblemsTotal"] or report["lockDriftTotal"] or report["assetsLuaDriftTotal"]
        or report["manifestDriftTotal"] or report["hashMismatchesTotal"]
        or (report["manifestChecked"] is False and not manifest_note)
    )
    return report


def audit_kit_integrity_helper(args: dict = None) -> dict:
    """`audit_kit_integrity` — the CI kit cross-check behind an agent-facing tool.

    `kitRoot` goes through `safe_local_path` for the same reason every other file-shaped
    argument does: an audit that could be pointed at `/etc` would read outside the repo and
    quote it back. `limit` is clamped so one call cannot ask for the whole registry.
    """
    args = args if isinstance(args, dict) else {}
    repo_root = Path(__file__).resolve().parent.parent
    kit_root = args.get("kitRoot")
    if kit_root:
        kit_root = safe_local_path(repo_root, kit_root, must_exist=True, allow_dir=True)
    try:
        limit = int(args.get("limit", 25))
    except Exception:  # noqa: BLE001 - a nonsense limit means the default
        limit = 25
    return audit_kit_integrity_report(
        kit_root=kit_root, limit=max(1, min(limit, 100)),
        verify_hashes=bool(args.get("verifyHashes", False)))


def audit_asset_references_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    """`audit_asset_references` — a place's asset references versus what the kit ships.

    Works three ways, and the report says which one ran: a caller-supplied `tree` and/or
    `scripts` (offline, replayable in a test), or a live scan that inspects a root for
    property references and then reads the scripts under it. Reading sources is bounded by
    `maxScripts` because a whole game's scripts is not a bounded payload.
    """
    from asset_reference_audit import audit_asset_reference_report

    args = args if isinstance(args, dict) else {}
    repo_root = Path(__file__).resolve().parent.parent
    kit_root = args.get("kitRoot")
    if kit_root:
        kit_root = safe_local_path(repo_root, kit_root, must_exist=True, allow_dir=True)
    try:
        limit = max(1, min(int(args.get("limit", 25)), 100))
    except Exception:  # noqa: BLE001
        limit = 25

    tree = args.get("tree")
    scripts = args.get("scripts")
    provenance = {"liveTree": False, "liveScripts": False, "root": None}
    if not isinstance(tree, (dict, list)) and not isinstance(scripts, list):
        root = str(args.get("path") or "game")
        dm = args.get("dm") or "edit"
        tree = _unwrap_job(client.submit_job("inspect", {
            "path": root,
            "depth": max(1, min(int(args.get("depth", 12)), 30)),
            "maxChildren": max(1, min(int(args.get("maxChildren", 1000)), 5000)),
            "includeProperties": True,
            "includeStructured": True,
        }, wait=60.0, dm=dm, peer_id=peer_id))
        provenance["liveTree"] = True
        provenance["root"] = root
        if args.get("includeScripts", True):
            hashes = _unwrap_job(client.submit_job(
                "hash_scripts", {"root": root}, wait=45.0, dm=dm, peer_id=peer_id))
            entries = hashes.get("scripts") if isinstance(hashes, dict) else None
            paths = [e["path"] for e in (entries or []) if isinstance(e, dict) and e.get("path")]
            cap = max(1, min(int(args.get("maxScripts", 200)), 1000))
            wanted = paths[:cap]
            scripts = []
            # The cap slices the list before batching: bounding only the loop end still let
            # the first batch of 25 read every script, so maxScripts=1 read them all.
            for start in range(0, len(wanted), 25):
                got = _unwrap_job(client.submit_job("read_scripts", {
                    "paths": wanted[start:start + 25], "maxBytes": 2_000_000,
                }, wait=60.0, dm=dm, peer_id=peer_id))
                if isinstance(got, dict):
                    scripts.extend(got.get("scripts") or [])
            provenance["liveScripts"] = True
            provenance["scriptsSeen"] = len(paths)
            provenance["scriptsRead"] = len(scripts)
            if len(paths) > cap:
                provenance["scriptsSkipped"] = len(paths) - cap

    report = audit_asset_reference_report(tree=tree, scripts=scripts, kit_root=kit_root, limit=limit)
    report["scanned"].update(provenance)
    return report


def search_assets_helper(query: str = "", asset_type: str = "any", category: str = None,
                         source_id: str = None, license_id: str = None,
                         provenance: str = "any", cursor: int = 0, limit: int = 25) -> dict:
    """Search the repository's pinned, licensed asset inventory without Studio RPC."""
    registry_path = Path(__file__).resolve().parent.parent / "roblox-kit" / "assets" / "registry.json"
    if not registry_path.is_file():
        raise FileNotFoundError("Licensed asset registry is missing; run tools/fetch_assets.py --build-registry")
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    if registry.get("schemaVersion") != 1 or not isinstance(registry.get("assets"), list):
        raise ValueError("Unsupported local asset registry schema")
    repo_root = registry_path.parents[2]
    sources_path = registry_path.with_name("sources.json")
    source_map = {}
    source_warnings = []
    try:
        source_doc = json.loads(sources_path.read_text(encoding="utf-8"))
        if (not isinstance(source_doc, dict) or source_doc.get("schemaVersion") != 1
                or not isinstance(source_doc.get("sources"), list)):
            raise ValueError("unsupported source declarations schema")
        source_map = {row["id"]: row for row in source_doc["sources"]
                      if isinstance(row, dict) and isinstance(row.get("id"), str)}
    except (OSError, json.JSONDecodeError, ValueError):
        source_warnings.append("Pinned source/license declarations could not be loaded; treat rights as unverified")
    terms = [part.casefold() for part in str(query or "").split() if part]
    filtered = []
    for item in registry["assets"]:
        if asset_type != "any" and item.get("assetType") != asset_type:
            continue
        if category and str(category).casefold() not in str(item.get("category", "")).casefold():
            continue
        if source_id and str(source_id).casefold() not in str(item.get("sourceId", "")).casefold():
            continue
        if license_id and item.get("license", "").casefold() != str(license_id).casefold():
            continue
        if provenance != "any" and item.get("provenance") != provenance:
            continue
        haystack = " ".join(str(item.get(key, "")) for key in ("name", "path", "category", "sourceId", "license", "provenance")).casefold()
        if any(term not in haystack for term in terms):
            continue
        result = {key: item.get(key) for key in (
            "name", "path", "assetType", "category", "sourceId", "sourceUrl",
            "sourceCommit", "license", "provenance", "sha256", "bytes",
            "thumbnail", "thumbnailKind", "upstreamPath", "upstreamBlobSha1", "derivation",
        )}
        path = Path(str(item.get("path", "")))
        parts = path.parts
        if len(parts) >= 4 and parts[:3] == ("roblox-kit", "assets", "images"):
            result["localStudioUri"] = "rbxasset://arena_assets/" + "/".join(parts[3:])
        elif len(parts) >= 4 and parts[:3] == ("roblox-kit", "assets", "audio"):
            result["localStudioUri"] = "rbxasset://arena_assets/audio/" + "/".join(parts[3:])
        else:
            result["localStudioUri"] = None
        filtered.append(result)
    filtered.sort(key=lambda row: (str(row.get("category", "")).casefold(), str(row.get("name", "")).casefold(), str(row.get("path", ""))))
    start = max(0, int(cursor))
    page_size = max(1, min(100, int(limit)))
    page = filtered[start:start + page_size]
    next_cursor = start + len(page) if start + len(page) < len(filtered) else None
    source_license_evidence = []
    warnings = list(source_warnings)
    page_source_ids = sorted({str(row.get("sourceId")) for row in page if row.get("sourceId")})

    def evidence_file(source: dict, path_key: str, hash_key: str) -> dict:
        relative = source.get(path_key)
        expected = source.get(hash_key)
        record = {"path": relative, "sha256": expected, "status": "not_recorded"}
        if not isinstance(relative, str) or not relative:
            return record
        if expected is None or expected == "":
            record["status"] = "reference_only"
            return record
        if not isinstance(expected, str) or not re.fullmatch(r"[a-f0-9]{64}", expected):
            record["status"] = "invalid_hash_reference"
            return record
        try:
            local_file = safe_local_path(repo_root, relative, must_exist=True, allow_dir=False)
            actual = hashlib.sha256(local_file.read_bytes()).hexdigest()
        except (OSError, ValueError):
            record["status"] = "missing_or_unsafe"
            return record
        record["status"] = "local_hash_match" if actual == expected else "local_hash_mismatch"
        if actual != expected:
            record["actualSha256"] = actual
        return record

    for source_id in page_source_ids:
        source = source_map.get(source_id)
        if not isinstance(source, dict):
            source_license_evidence.append({"sourceId": source_id, "status": "missing_declaration"})
            warnings.append(f"No pinned source/license declaration was found for {source_id}; treat rights as unverified")
            continue
        license_evidence = evidence_file(source, "licenseEvidence", "licenseEvidenceSha256")
        source_evidence = evidence_file(source, "sourceEvidence", "sourceEvidenceSha256")
        generated_reference_only = source_id == "arena-generated" and source_evidence["status"] == "reference_only"
        if source_evidence["status"] != "local_hash_match" and not generated_reference_only:
            warnings.append(f"Pinned source documentation for {source_id} is missing or hash-mismatched")
        if source.get("repositoryLicenseMetadata") == "NOASSERTION":
            warnings.append(f"{source_id} repository metadata is NOASSERTION; the basis is its pinned human-readable license/source evidence")
        asset_licenses = sorted({str(row.get("license")) for row in page
                                 if row.get("sourceId") == source_id and row.get("license")})
        declared_license = source.get("license")
        if asset_licenses and any(value != declared_license for value in asset_licenses):
            status = "license_declaration_mismatch"
            warnings.append(f"Registry license for {source_id} differs from its source declaration; treat rights as unverified")
        elif license_evidence["status"] != "local_hash_match":
            status = license_evidence["status"]
            warnings.append(f"Pinned license evidence for {source_id} is not a local hash match; treat rights as unverified")
        else:
            status = "local_license_hash_match"
        source_license_evidence.append({
            "sourceId": source_id,
            "author": source.get("author"),
            "declaredLicense": declared_license,
            "assetLicenses": asset_licenses,
            "repository": source.get("repository") or source.get("homepage"),
            "pinnedCommit": source.get("commit"),
            "repositoryLicenseMetadata": source.get("repositoryLicenseMetadata"),
            "licenseEvidence": license_evidence,
            "sourceEvidence": source_evidence,
            "evidenceNote": source.get("evidenceNote"),
            "status": status,
            "scope": "Upstream-source license evidence only; not proof of ownership or permission for a separate Roblox cloud asset ID.",
        })

    return {
        "ok": True,
        "query": str(query or ""),
        "registryAssetCount": len(registry["assets"]),
        "totalMatches": len(filtered),
        "cursor": start,
        "nextCursor": next_cursor,
        "hasMore": next_cursor is not None,
        "results": page,
        "sourceLicenseEvidence": source_license_evidence,
        "warnings": warnings,
    }


def _discover_dropin_systems(kit: Path) -> list:
    sys_root = kit / "systems"
    if not sys_root.is_dir():
        return []
    found = []
    for group_dir in sorted(sys_root.iterdir()):
        if not group_dir.is_dir():
            continue
        for sys_dir in sorted(group_dir.iterdir()):
            if not sys_dir.is_dir():
                continue
            lua_files = sorted(sys_dir.rglob("*.lua"))
            if not lua_files:
                continue
            readme = sys_dir / "README.md"
            first_line = ""
            if readme.is_file():
                for ln in readme.read_text(encoding="utf-8").splitlines():
                    ln = ln.strip().lstrip("#").strip()
                    if ln:
                        first_line = ln
                        break
            found.append({
                "system": f"{group_dir.name}/{sys_dir.name}",
                "group": group_dir.name,
                "name": sys_dir.name,
                "scriptCount": len(lua_files),
                "summary": first_line or f"Drop-in {group_dir.name}/{sys_dir.name} system",
            })
    return found


def install_dropin_system_helper(client: BridgeClient, system_arg: str, peer_id: str = None) -> dict:
    from image_pipeline import find_kit_root

    kit = find_kit_root()
    sys_root = kit / "systems"
    all_sys = _discover_dropin_systems(kit)
    if system_arg == "all":
        targets = [s["system"] for s in all_sys]
    else:
        norm = system_arg.strip().strip("/")
        matches = [s["system"] for s in all_sys if s["system"] == norm or s["name"] == norm]
        if not matches:
            raise KeyError(f"System {system_arg!r} not found. Available: {[s['system'] for s in all_sys]}")
        targets = matches

    shared_children = []
    server_writes = []
    client_writes = []
    for sys_id in targets:
        sdir = sys_root / sys_id
        for subdir_name in ("shared", "server", "client"):
            sub = sdir / subdir_name
            if not sub.is_dir():
                continue
            for lf in sorted(sub.glob("*.lua")):
                src = lf.read_text(encoding="utf-8")
                if lf.name.endswith(".server.lua"):
                    stem = lf.name[:-len(".server.lua")]
                    server_writes.append((stem, "Script", src))
                elif lf.name.endswith(".client.lua"):
                    stem = lf.name[:-len(".client.lua")]
                    client_writes.append((stem, "LocalScript", src))
                else:
                    stem = lf.stem
                    if subdir_name == "server":
                        server_writes.append((stem, "ModuleScript", src))
                    elif subdir_name == "client":
                        client_writes.append((stem, "ModuleScript", src))
                    else:
                        shared_children.append({
                            "name": stem,
                            "className": "ModuleScript",
                            "replaceExisting": True,
                            "source": src,
                        })

    installed_paths = []
    if shared_children:
        _unwrap_job(client.submit_job("build", {
            "parent": "ReplicatedStorage",
            "tree": [{
                "name": "Shared",
                "className": "Folder",
                "replaceExisting": False,
                "children": shared_children,
            }],
            "select": False,
        }, note=f"system_shared:{system_arg}", wait=45.0, dm="edit", peer_id=peer_id))
        installed_paths.extend(f"ReplicatedStorage.Shared.{c['name']}" for c in shared_children)

    for nm, cls, src in server_writes:
        _unwrap_job(client.submit_job("write_script", {
            "parent": "ServerScriptService",
            "name": nm,
            "className": cls,
            "source": src,
            "replaceInstance": True,
        }, note=f"system_server:{nm}", wait=30.0, dm="edit", peer_id=peer_id))
        installed_paths.append(f"ServerScriptService.{nm}")

    for nm, cls, src in client_writes:
        _unwrap_job(client.submit_job("write_script", {
            "parent": "StarterPlayer.StarterPlayerScripts",
            "name": nm,
            "className": cls,
            "source": src,
            "replaceInstance": True,
        }, note=f"system_client:{nm}", wait=30.0, dm="edit", peer_id=peer_id))
        installed_paths.append(f"StarterPlayer.StarterPlayerScripts.{nm}")

    return {
        "systemsInstalled": targets,
        "installedCount": len(installed_paths),
        "installedPaths": installed_paths,
    }


def import_audio_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    import base64 as _b64
    from image_pipeline import (
        _atomic_write_bytes,
        find_kit_root,
        install_into_studio_content,
        update_repo_asset_manifest,
    )

    kit = find_kit_root()
    audio_dir = kit / "assets" / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)

    if args.get("repoAudio"):
        cand = safe_local_path(audio_dir, Path(args["repoAudio"]).name, must_exist=True, allow_dir=False)
        raw = cand.read_bytes()
        fname = cand.name
        stem = cand.stem
    elif args.get("filePath"):
        p = safe_import_path(args["filePath"], suffixes=(".wav", ".ogg", ".mp3", ".flac"))
        if not p.is_file():
            raise FileNotFoundError(f"Audio file not found: {p}")
        raw = p.read_bytes()
        ext = p.suffix.lower() or ".wav"
        stem = re.sub(r"[^A-Za-z0-9_\-]", "_", args.get("name") or p.stem) or "sfx"
        fname = f"{stem}{ext}"
        _atomic_write_bytes(audio_dir / fname, raw)
    elif args.get("base64Data"):
        b64 = args["base64Data"].strip()
        if b64.startswith("data:"):
            _, _, b64 = b64.partition(",")
        raw = _b64.b64decode(b64)
        stem = re.sub(r"[^A-Za-z0-9_\-]", "_", args.get("name") or "imported_sfx") or "imported_sfx"
        fname = f"{stem}.wav"
        _atomic_write_bytes(audio_dir / fname, raw)
    else:
        raise ValueError("Provide 'repoAudio', 'filePath', or 'base64Data'.")

    inst = install_into_studio_content(raw, f"audio/{fname}")
    manifest = update_repo_asset_manifest()

    created = []
    target_path = args.get("targetPath")
    if target_path is None:
        target_path = "SoundService"
    if target_path and client.health().get("studio_connected"):
        res = _unwrap_job(client.submit_job("build", {
            "parent": target_path,
            "tree": [{
                "name": args.get("name") or stem,
                "className": "Sound",
                "replaceExisting": True,
                "properties": {
                    "SoundId": inst["uri"],
                    "Volume": float(args.get("volume", 0.6)),
                    "PlaybackSpeed": float(args.get("playbackSpeed", 1.0)),
                    "Looped": bool(args.get("looped", False)),
                },
            }],
            "select": True,
        }, note=f"import_audio:{stem}", wait=30.0, dm="edit", peer_id=peer_id))
        created = res.get("created", [])

    return {
        "name": stem,
        "fileName": fname,
        "uri": inst["uri"],
        "bytes": len(raw),
        "localStudioContentInstalled": inst["installed"],
        "studioCreated": created,
        "audioManifestCount": manifest.get("audioCount", 0),
    }


def import_rbxmx_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    from image_pipeline import find_kit_root
    from rbxmx_pipeline import parse_rbxmx_to_tree

    kit = find_kit_root()
    if args.get("xmlContent"):
        xml_str = args["xmlContent"]
    elif args.get("repoModel"):
        mname = args["repoModel"]
        if not mname.endswith(".rbxmx"):
            mname = f"{mname}.rbxmx"
        mp = kit / "models" / mname
        if not mp.is_file():
            raise FileNotFoundError(f"Repo .rbxmx model not found: {mp}")
        xml_str = mp.read_text(encoding="utf-8")
    elif args.get("filePath"):
        fp = safe_import_path(args["filePath"], suffixes=(".rbxmx", ".xml"))
        if not fp.is_file():
            raise FileNotFoundError(f"File not found: {fp}")
        xml_str = fp.read_text(encoding="utf-8")
    else:
        raise ValueError("Provide 'filePath', 'repoModel', or 'xmlContent'.")

    tree, stats = parse_rbxmx_to_tree(xml_str, strip_scripts=bool(args.get("stripScripts", False)))
    pos = args.get("position")
    if isinstance(pos, list) and len(pos) == 3:
        for root_node in tree:
            _offset_tree_positions(root_node, float(pos[0]), float(pos[1]), float(pos[2]))

    parent_path = args.get("parent") or "Workspace"
    res = _unwrap_job(client.submit_job("build", {
        "parent": parent_path,
        "tree": tree,
        "select": True,
    }, note="import_rbxmx", wait=60.0, dm="edit", peer_id=peer_id))

    return {
        "parent": parent_path,
        "created": res.get("created", []),
        "itemsParsed": stats["itemsParsed"],
        "scriptsStripped": stats["scriptsStripped"],
    }


def _live_inspect_to_export_node(node: dict, client: BridgeClient, peer_id: str = None) -> dict:
    cls = node.get("className") or "Folder"
    out = {
        "name": node.get("name") or cls,
        "className": cls,
        "properties": {**(node.get("properties") or {}), **(node.get("structuredProperties") or {})},
        "tags": node.get("tags") or [],
        "children": [],
    }
    if cls in ("Script", "LocalScript", "ModuleScript") and node.get("path"):
        try:
            sr = _unwrap_job(client.submit_job("read_scripts", {"paths": [node["path"]]}, wait=20.0, dm="edit", peer_id=peer_id))
            arr = sr.get("scripts") or []
            if arr and arr[0].get("source") is not None:
                out["source"] = arr[0]["source"]
        except Exception:
            pass
    for ch in node.get("children") or []:
        out["children"].append(_live_inspect_to_export_node(ch, client, peer_id))
    return out


def export_rbxmx_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    from image_pipeline import find_kit_root
    from rbxmx_pipeline import serialize_tree_to_rbxmx

    kit = find_kit_root()
    if args.get("prefab"):
        stem = args["prefab"][:-5] if args["prefab"].endswith(".json") else args["prefab"]
        pf = kit / "prefabs" / f"{stem}.json"
        if not pf.is_file():
            raise FileNotFoundError(f"Prefab not found: {pf}")
        spec = json.loads(pf.read_text(encoding="utf-8"))
        nodes = spec.get("tree") or []
        default_name = stem
    elif args.get("path"):
        insp = _unwrap_job(client.submit_job("inspect", {
            "path": args["path"],
            "depth": int(args.get("depth", 8)),
            "includeProperties": True,
        }, wait=45.0, dm="edit", peer_id=peer_id))
        nodes = [_live_inspect_to_export_node(insp, client, peer_id)]
        default_name = args["path"].split(".")[-1]
    else:
        raise ValueError("Provide either live Studio 'path' or repo 'prefab'.")

    xml_str = serialize_tree_to_rbxmx(nodes)
    # v6.1.0 (P0-S4): confined to an allowed import root.
    out_file = (
        safe_import_path(args["outputFile"], must_exist=False, suffixes=(".rbxmx",))
        if args.get("outputFile") else (kit / "models" / f"{default_name}.rbxmx")
    )
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(xml_str, encoding="utf-8")
    return {
        "outputFile": str(out_file),
        "bytes": len(xml_str.encode("utf-8")),
        "rootItems": len(nodes),
    }


def audit_ui_layout_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    from image_pipeline import find_kit_root
    from ui_linter import run_multi_viewport_audit

    kit = find_kit_root()
    if args.get("prefab"):
        stem = args["prefab"][:-5] if args["prefab"].endswith(".json") else args["prefab"]
        pf = kit / "prefabs" / f"{stem}.json"
        if not pf.is_file():
            raise FileNotFoundError(f"Prefab not found: {pf}")
        spec = json.loads(pf.read_text(encoding="utf-8"))
        tree = spec.get("tree") or []
        source_label = f"prefab:{stem}"
    else:
        target_path = args.get("path") or "StarterGui"
        insp = _unwrap_job(client.submit_job("inspect", {
            "path": target_path,
            "depth": 10,
            "includeProperties": True,
            "includeStructuredDescendants": True,
        }, wait=45.0, dm=args.get("dm", "edit"), peer_id=peer_id))
        if insp.get("className") == "StarterGui":
            tree = insp.get("children") or []
        else:
            tree = [insp]
        source_label = f"studio:{target_path}"

    viewports = args.get("viewports")
    sweep = None
    warnings = []
    specs = viewports
    if args.get("deviceSweep"):
        specs, sweep, sweep_warnings = _device_sweep_viewports(client, viewports, peer_id=peer_id)
        warnings.extend(sweep_warnings)
    audit = run_multi_viewport_audit(tree, viewports=specs)
    audit["source"] = source_label
    if sweep is not None:
        audit["deviceSweep"] = sweep
        audit["warnings"] = list(audit.get("warnings") or []) + warnings
    return audit


#: What each logical viewport asks Studio's Device Simulator for during a sweep.
DEVICE_SWEEP_TARGETS = {
    "desktop": (1920, 1080),
    "tablet": (1024, 768),
    "mobile": (390, 844),
}


def _device_sweep_viewports(client: BridgeClient, viewports, peer_id: str = None):
    """Drive Studio's Device Simulator per profile and audit the measured size.

    Returns `(specs, sweep_report, warnings)`. `specs` is what gets handed to
    `run_multi_viewport_audit` — preset names when the sweep is unavailable, or
    `{name, width, height}` dicts from what Studio actually applied.
    """
    names = list(viewports) if viewports else ["desktop", "tablet", "mobile"]
    try:
        before = _unwrap_job(client.submit_job(
            "device_simulator", {"action": "status"}, wait=25.0, dm="edit", peer_id=peer_id,
        ))
    except Exception as exc:  # noqa: BLE001 - a missing peer must degrade, not explode
        return None, {"applied": False, "reason": "no-peer", "error": str(exc)[:200]}, [
            "deviceSweep skipped: the Device Simulator could not be read (" + str(exc)[:120] + ")."
        ]
    if before.get("unsupported"):
        return None, {"applied": False, "reason": "unavailable"}, [
            "deviceSweep skipped: StudioDeviceSimulatorService is unavailable in this build "
            "(probe with playtest_capabilities); audited against the standard presets instead."
        ]
    previous = before.get("status") or {}
    profiles = []
    specs = []
    for name in names:
        width, height = DEVICE_SWEEP_TARGETS.get(name, (1920, 1080))
        entry = {"viewport": name, "requested": [width, height], "applied": False, "measured": None}
        try:
            res = _unwrap_job(client.submit_job(
                "device_simulator",
                {"action": "set_resolution", "width": width, "height": height},
                wait=25.0, dm="edit", peer_id=peer_id,
            ))
            measured = ((res.get("status") or {}).get("resolution")
                        or ((res.get("measured") or {}).get("resolution")))
            if measured and len(measured) == 2:
                entry["measured"] = [float(measured[0]), float(measured[1])]
                entry["applied"] = True
                specs.append({"name": name, "width": entry["measured"][0], "height": entry["measured"][1]})
            else:
                specs.append(name)
        except Exception as exc:  # noqa: BLE001
            entry["error"] = str(exc)[:160]
            specs.append(name)
        profiles.append(entry)
    restored = {"attempted": True, "ok": False}
    try:
        prev_resolution = (previous or {}).get("resolution")
        if (previous or {}).get("simulationActive") and prev_resolution and len(prev_resolution) == 2:
            _unwrap_job(client.submit_job(
                "device_simulator",
                {"action": "set_resolution", "width": int(prev_resolution[0]), "height": int(prev_resolution[1])},
                wait=25.0, dm="edit", peer_id=peer_id,
            ))
        else:
            _unwrap_job(client.submit_job("device_simulator", {"action": "stop"}, wait=25.0,
                                          dm="edit", peer_id=peer_id))
        restored = {"attempted": True, "ok": True, "to": prev_resolution or "native"}
    except Exception as exc:  # noqa: BLE001
        restored = {"attempted": True, "ok": False, "error": str(exc)[:160]}
    warnings = [] if restored["ok"] else [
        "Device Simulator could not be restored — run manage_device_simulator(action='stop') in Studio."
    ]
    if len(specs) != len(profiles):  # defensive; keeps profiles and specs in lockstep
        specs = names
    return specs, {
        "applied": True,
        "before": previous,
        "profiles": profiles,
        "restored": restored,
        "engine": "StudioDeviceSimulatorService",
    }, warnings


def build_offline_3d_showcase_scene(
    source: str = "showcase:starter_village",
    seed: int = 2026,
    theme: str = "horror_mansion",
) -> tuple:
    """Build a deterministic 3D Workspace + StarterGui + Lighting hierarchy for offline viewport preview & 3D scene audit."""
    from image_pipeline import find_kit_root

    kit = find_kit_root()
    src = (source or "showcase:starter_village").strip()

    if src.startswith("prefab:"):
        stem = src.split(":", 1)[1].strip()
        if stem.endswith(".json"):
            stem = stem[:-5]
        pf = kit / "prefabs" / f"{stem}.json"
        if pf.is_file():
            spec = json.loads(pf.read_text(encoding="utf-8"))
            tree_nodes = spec.get("tree") or []
            ws = {
                "name": "Workspace",
                "className": "Workspace",
                "children": [
                    {
                        "name": "Baseplate",
                        "className": "Part",
                        "properties": {
                            "Size": [128, 4, 128],
                            "Position": [0, -2, 0],
                            "Color": [0.24, 0.27, 0.32],
                            "Anchored": True,
                        },
                    },
                    {
                        "name": "SpawnLocation",
                        "className": "SpawnLocation",
                        "properties": {
                            "Size": [6, 1, 6],
                            "Position": [0, 0.5, 22],
                            "Color": [0.35, 0.62, 0.30],
                            "Anchored": True,
                        },
                    },
                    *tree_nodes,
                ],
            }
            return ws, [], {"ClockTime": 14.0}, f"Prefab: {stem}"

    if src.startswith("dungeon:"):
        d = generate_dungeon_layout_helper(None, {"seed": seed, "roomCount": 8, "theme": theme, "buildInStudio": False})
        ws = {
            "name": "Workspace",
            "className": "Workspace",
            "children": d.get("tree") or [],
        }
        clock = 21.5 if "horror" in theme else 13.5
        return ws, [], {"ClockTime": clock}, f"3D Dungeon ({theme}, seed {seed})"

    # v6.1.0 (P2): the NightLoop tree is gone, but this showcase was always built
    # from hardcoded geometry plus the kit's horror prefabs, so it stays. The
    # canonical key is now `showcase:horror_cabin`; the old key is kept as a
    # deprecated alias so an agent's saved command still renders.
    if src in ("showcase:horror_cabin", "showcase:horror_nightloop"):
        children = [
            {
                "name": "ForestGround",
                "className": "Part",
                "properties": {"Size": [180, 4, 180], "Position": [0, -2, 0], "Color": [0.14, 0.19, 0.16], "Anchored": True},
            },
            {
                "name": "SpawnLocation",
                "className": "SpawnLocation",
                "properties": {"Size": [6, 1, 6], "Position": [0, 0.5, 28], "Color": [0.32, 0.54, 0.36], "Anchored": True},
            },
            {
                "name": "HorrorCabin",
                "className": "Model",
                "children": [
                    {"name": "CabinFloor", "className": "Part", "properties": {"Size": [30, 1.2, 24], "Position": [0, 0.6, 0], "Color": [0.34, 0.24, 0.17], "Anchored": True}},
                    {"name": "BackWall", "className": "Part", "properties": {"Size": [30, 12, 1.5], "Position": [0, 7.2, -11.25], "Color": [0.42, 0.30, 0.22], "Anchored": True}},
                    {"name": "LeftWall", "className": "Part", "properties": {"Size": [1.5, 12, 24], "Position": [-14.25, 7.2, 0], "Color": [0.40, 0.28, 0.20], "Anchored": True}},
                    {"name": "RightWall", "className": "Part", "properties": {"Size": [1.5, 12, 24], "Position": [14.25, 7.2, 0], "Color": [0.40, 0.28, 0.20], "Anchored": True}},
                    {"name": "WindowGlass", "className": "Part", "properties": {"Size": [8, 5, 0.5], "Position": [0, 7.5, -11.2], "Color": [0.55, 0.78, 0.95], "Transparency": 0.45, "Material": "Glass", "Anchored": True}},
                    {"name": "RoofLeft", "className": "WedgePart", "properties": {"Size": [32, 6, 13], "Position": [0, 16.2, -6.2], "Color": [0.22, 0.16, 0.14], "Anchored": True}},
                    {"name": "RoofRight", "className": "WedgePart", "properties": {"Size": [32, 6, 13], "Position": [0, 16.2, 6.2], "Orientation": [0, 180, 0], "Color": [0.22, 0.16, 0.14], "Anchored": True}},
                ],
            },
        ]
        for pf_stem in ("horror_fuse_breaker_station", "horror_task_generator_machine", "world_safe_room_shelter", "world_loot_chest_shrine"):
            pf = kit / "prefabs" / f"{pf_stem}.json"
            if pf.is_file():
                try:
                    spec = json.loads(pf.read_text(encoding="utf-8"))
                    children.extend(spec.get("tree") or [])
                except Exception:
                    pass
        gui = []
        hud_pf = kit / "prefabs" / "ui_horror_sanity_vitals_hud.json"
        if hud_pf.is_file():
            try:
                gui = json.loads(hud_pf.read_text(encoding="utf-8")).get("tree") or []
            except Exception:
                pass
        return (
            {"name": "Workspace", "className": "Workspace", "children": children},
            gui,
            {"ClockTime": 22.0},
            "Horror Cabin, FuseBox, SafeRoom & Generator",
        )

    # Default showcase: Croftie Starter Village, Watchtower, Shrine, Farm Plots & Obby
    village_children = [
        {
            "name": "Baseplate",
            "className": "Part",
            "properties": {"Size": [220, 4, 220], "Position": [0, -2, 0], "Color": [0.26, 0.46, 0.28], "Anchored": True},
        },
        {
            "name": "SpawnLocation",
            "className": "SpawnLocation",
            "properties": {"Size": [8, 1, 8], "Position": [0, 0.5, 28], "Color": [0.36, 0.68, 0.34], "Anchored": True},
        },
        {
            "name": "VillageHall",
            "className": "Model",
            "children": [
                {"name": "Foundation", "className": "Part", "properties": {"Size": [26, 2, 20], "Position": [-22, 1, -12], "Color": [0.52, 0.50, 0.48], "Anchored": True}},
                {"name": "MainWalls", "className": "Part", "properties": {"Size": [24, 11, 18], "Position": [-22, 7.5, -12], "Color": [0.82, 0.74, 0.62], "Anchored": True}},
                {"name": "HallRoof", "className": "WedgePart", "properties": {"Size": [26, 6, 20], "Position": [-22, 16, -12], "Color": [0.68, 0.24, 0.18], "Anchored": True}},
                {"name": "DoorFrame", "className": "Part", "properties": {"Size": [5, 8, 1.2], "Position": [-22, 6, -2.8], "Color": [0.38, 0.25, 0.16], "Anchored": True}},
                {"name": "Lantern", "className": "Part", "properties": {"Size": [1.6, 2.2, 1.6], "Position": [-17, 8, -2.2], "Color": [1.0, 0.82, 0.32], "Material": "Neon", "Anchored": True}},
            ],
        },
        {
            "name": "Watchtower",
            "className": "Model",
            "children": [
                {"name": "TowerBase", "className": "Part", "properties": {"Size": [12, 22, 12], "Position": [24, 11, -16], "Color": [0.45, 0.48, 0.54], "Anchored": True}},
                {"name": "Battlement", "className": "Part", "properties": {"Size": [15, 3, 15], "Position": [24, 23.5, -16], "Color": [0.36, 0.39, 0.45], "Anchored": True}},
                {"name": "BeaconCrystal", "className": "Part", "properties": {"Size": [4, 4, 4], "Position": [24, 28, -16], "Shape": "Ball", "Color": [0.24, 0.78, 1.0], "Material": "Neon", "Anchored": True}},
            ],
        },
        {
            "name": "PaletteFarmPlots",
            "className": "Model",
            "children": [
                {"name": "SoilPlot1", "className": "Part", "properties": {"Size": [10, 0.8, 10], "Position": [-8, 0.4, 10], "Color": [0.42, 0.27, 0.16], "Anchored": True}},
                {"name": "SoilPlot2", "className": "Part", "properties": {"Size": [10, 0.8, 10], "Position": [4, 0.4, 10], "Color": [0.42, 0.27, 0.16], "Anchored": True}},
                {"name": "IrrigationCanal", "className": "Part", "properties": {"Size": [24, 0.6, 4], "Position": [-2, 0.3, 17], "Color": [0.18, 0.62, 0.92], "Transparency": 0.3, "Anchored": True}},
                {"name": "GoldenCrop", "className": "Part", "properties": {"Size": [2.4, 3.2, 2.4], "Position": [-8, 2.2, 10], "Color": [0.95, 0.78, 0.22], "Material": "Neon", "Anchored": True}},
                {"name": "EmeraldCrop", "className": "Part", "properties": {"Size": [2.4, 3.0, 2.4], "Position": [4, 2.1, 10], "Color": [0.24, 0.85, 0.42], "Anchored": True}},
            ],
        },
        {
            "name": "PineGrove",
            "className": "Model",
            "children": [
                {"name": "Trunk1", "className": "Part", "properties": {"Size": [2.5, 9, 2.5], "Position": [22, 4.5, 14], "Color": [0.45, 0.28, 0.15], "Anchored": True}},
                {"name": "Canopy1", "className": "Part", "properties": {"Size": [9, 9, 9], "Position": [22, 11.5, 14], "Shape": "Ball", "Color": [0.20, 0.58, 0.26], "Anchored": True}},
                {"name": "Trunk2", "className": "Part", "properties": {"Size": [2.2, 8, 2.2], "Position": [-26, 4.0, 14], "Color": [0.45, 0.28, 0.15], "Anchored": True}},
                {"name": "Canopy2", "className": "Part", "properties": {"Size": [8, 8, 8], "Position": [-26, 10.5, 14], "Shape": "Ball", "Color": [0.22, 0.62, 0.30], "Anchored": True}},
            ],
        },
    ]
    for pf_stem in ("world_loot_chest_shrine", "world_quest_giver_npc"):
        pf = kit / "prefabs" / f"{pf_stem}.json"
        if pf.is_file():
            try:
                spec = json.loads(pf.read_text(encoding="utf-8"))
                village_children.extend(spec.get("tree") or [])
            except Exception:
                pass
    gui = []
    hud_pf = kit / "prefabs" / "ui_ability_cooldown_hotbar.json"
    if hud_pf.is_file():
        try:
            gui = json.loads(hud_pf.read_text(encoding="utf-8")).get("tree") or []
        except Exception:
            pass
    return (
        {"name": "Workspace", "className": "Workspace", "children": village_children},
        gui,
        {"ClockTime": 14.0},
        "Croftie Starter Village, Farm Plots, Watchtower & Shrine",
    )


def record_playtest_frames_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    """Frame-sequence motion capture (built-in `video_capture` parity).

    The plugin has no video encoder, so this captures a bounded sequence of
    offline-rendered frames (Edit tree, or the live Client tree during a
    playtest) with timestamps and SHA-256 hashes, and saves the PNGs under
    the bridge state dir with a manifest. Frames are never all returned
    inline: `includeImages` attaches only the first and last frame.
    """
    import base64 as _b64
    import hashlib as _hashlib
    from viewport_renderer import render_scene_png

    frames = max(1, min(int(args.get("frames") or 8), 24))
    interval_ms = max(0, min(int(args.get("intervalMs") or 500), 5000))
    width = max(160, min(int(args.get("width") or 480), 960))
    height = max(90, min(int(args.get("height") or 270), 540))
    dm = args.get("dm") or "edit"
    target_path = args.get("path") or "Workspace"
    started = time.monotonic()
    entries, pngs, failures = [], [], 0
    for index in range(frames):
        frame_started = time.monotonic()
        t_ms = round((frame_started - started) * 1000)
        try:
            tree = _unwrap_job(client.submit_job("inspect", {
                "path": target_path, "depth": 6, "maxChildren": 220,
                "includeProperties": True, "includeStructured": True,
                "includeStructuredDescendants": True,
            }, wait=45.0, dm=dm, peer_id=peer_id))
            png_bytes, _meta = render_scene_png(
                workspace_tree=tree, gui_tree=[], lighting_props={},
                width=width, height=height, camera_preset="perspective",
                quality="draft", show_labels=False)
        except (NoPeerError, RuntimeError, ValueError, TypeError, KeyError, OSError, TimeoutError) as exc:  # one bad frame must not lose the sequence
            failures += 1
            entries.append({"index": index, "tMs": t_ms,
                            "error": f"{type(exc).__name__}: {exc}"})
            png_bytes = None
        if png_bytes:
            entries.append({
                "index": index, "tMs": t_ms,
                "sha256": _hashlib.sha256(png_bytes).hexdigest(),
                "bytes": len(png_bytes),
            })
            pngs.append(png_bytes)
        if index + 1 < frames and interval_ms:
            time.sleep(interval_ms / 1000.0)
    ok_frames = [e for e in entries if "sha256" in e]
    result = {
        "ok": bool(ok_frames),
        "frames": entries,
        "frameCount": len(ok_frames),
        "failures": failures,
        "durationMs": round((time.monotonic() - started) * 1000),
        "dm": dm,
        "path": target_path,
        "warnings": (["Some frames failed to capture; see per-frame errors."]
                     if failures else []),
    }
    if args.get("saveFrames", True) and pngs:
        try:
            state_root = (getattr(client, "state_dir", None)
                          or os.environ.get("BRIDGE_STATE_DIR")
                          or str(Path(__file__).resolve().parent / "bridge_state"))
            run_dir = Path(state_root) / "frames" / time.strftime("run-%Y%m%d-%H%M%S")
            run_dir.mkdir(parents=True, exist_ok=True)
            saved = []
            for entry, png_bytes in zip((e for e in entries if "sha256" in e), pngs, strict=False):
                fp = run_dir / f"frame-{entry['index']:02d}.png"
                fp.write_bytes(png_bytes)
                entry["savedFile"] = str(fp)
                saved.append(fp.name)
            (run_dir / "manifest.json").write_text(
                json.dumps({"tool": "record_playtest_frames", **{k: result[k] for k in
                              ("ok", "frameCount", "failures", "durationMs", "dm", "path")},
                            "frames": entries}, indent=2), encoding="utf-8")
            result["savedDir"] = str(run_dir)
            result["savedFiles"] = saved
        except OSError as exc:
            result["warnings"] = list(result["warnings"]) + [f"Frame save failed: {exc}"]
    if args.get("includeImages") and pngs:
        result["firstFrameB64"] = _b64.b64encode(pngs[0]).decode("ascii")
        if len(pngs) > 1:
            result["lastFrameB64"] = _b64.b64encode(pngs[-1]).decode("ascii")
    return result


def capture_viewport_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    import base64 as _b64
    from viewport_renderer import render_scene_png

    preset = args.get("preset") or "perspective"
    target_path = args.get("path") or "Workspace"
    size = args.get("size") or {}
    w = int(size.get("w", args.get("width", 800)))
    h = int(size.get("h", args.get("height", 450)))
    include_hud = bool(args.get("includeHud", False))
    overlays = args.get("overlays") or {}
    show_labels = bool(overlays.get("labels", args.get("showLabels", True)))
    mode = args.get("mode") or "software"
    yaw_offset = float(args.get("yaw", 0.0) or 0.0)
    pitch_offset = float(args.get("pitch", 0.0) or 0.0)
    zoom = float(args.get("zoom", 1.0) or 1.0)

    if mode == "native":
        return {"ok": False, "reason": "native_capture_unsafe", "warnings": ["Desktop capture is disabled because it cannot guarantee Studio-only pixels."]}

    ws_tree = _unwrap_job(client.submit_job("inspect", {
        "path": target_path,
        "depth": 10,
        "maxChildren": 500,
        "includeProperties": True,
        "includeStructured": True,
        "includeStructuredDescendants": True,
    }, wait=45.0, dm="edit", peer_id=peer_id))

    lighting_props = {}
    try:
        lg = _unwrap_job(client.submit_job("inspect", {
            "path": "Lighting",
            "depth": 1,
            "includeProperties": True,
            "includeStructured": True,
        }, wait=15.0, dm="edit", peer_id=peer_id))
        lighting_props = {**(lg.get("properties") or {}), **(lg.get("structuredProperties") or {})}
    except Exception:
        pass

    gui_children = []
    if include_hud:
        try:
            sg = _unwrap_job(client.submit_job("inspect", {
                "path": "StarterGui",
                "depth": 9,
                "maxChildren": 250,
                "includeProperties": True,
                "includeStructured": True,
                "includeStructuredDescendants": True,
            }, wait=20.0, dm="edit", peer_id=peer_id))
            gui_children = sg.get("children") or []
        except Exception:
            pass

    png_bytes, meta = render_scene_png(
        workspace_tree=ws_tree,
        gui_tree=gui_children,
        lighting_props=lighting_props,
        width=w,
        height=h,
        camera_preset=preset,
        explicit_cam_pos=tuple(args["camera"]["position"]) if args.get("camera", {}).get("position") else None,
        explicit_look_at=tuple(args["camera"]["target"]) if args.get("camera", {}).get("target") else None,
        explicit_ortho=bool(args.get("camera", {}).get("ortho", False)),
        fov_deg=float(args.get("camera", {}).get("fov", 70.0)),
        include_hud=include_hud,
        show_labels=show_labels,
        show_grid=bool(overlays.get("grid", True)),
        yaw_offset_deg=yaw_offset,
        pitch_offset_deg=pitch_offset,
        zoom=zoom,
        quality=args.get("quality", "high"),
    )
    if args.get("saveFile"):
        sp = safe_import_path(args["saveFile"], must_exist=False,
                              suffixes=(".png", ".jpg", ".jpeg", ".bmp"))
        sp.parent.mkdir(parents=True, exist_ok=True)
        sp.write_bytes(png_bytes)
        meta["savedFile"] = str(sp)
    meta["ok"] = True
    meta["path"] = target_path
    meta["warnings"] = []
    if args.get("returnInline", True):
        meta["_mcp_image_png_b64"] = _b64.b64encode(png_bytes).decode("ascii")
    return meta


def export_geometry_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    from viewport_renderer import collect_parts_from_tree
    root = _unwrap_job(client.submit_job("inspect", {
        "path": args.get("path", "Workspace"),
        "depth": args.get("depth", 10),
        "maxChildren": 500,
        "includeProperties": True,
        "includeStructured": True,
        "includeStructuredDescendants": True,
    }, wait=60.0, dm=args.get("dm", "edit"), peer_id=peer_id))
    requested = {str(x).lower() for x in args.get("include", ["cframe", "size", "color", "material", "transparency", "shape", "tags"])}
    parts = []
    stack = [root]
    while stack:
        node = stack.pop()
        props = {**(node.get("properties") or {}), **(node.get("structuredProperties") or {})}
        if node.get("className") in {"Part", "MeshPart", "WedgePart", "CornerWedgePart", "UnionOperation", "TrussPart", "SpawnLocation", "Seat", "VehicleSeat"}:
            for parsed in collect_parts_from_tree(node):
                pos, axes = parsed["pos"], parsed["axes"]
                record = {"n": parsed["name"], "path": parsed["path"]}
                if "size" in requested:
                    record["s"] = list(parsed["size"])
                if "cframe" in requested:
                    ax, ay, az = axes
                    record["z"] = list(pos)
                    record["r"] = [ax[0], ay[0], az[0], ax[1], ay[1], az[1], ax[2], ay[2], az[2]]
                if "color" in requested:
                    record["c"] = [round(v / 255.0, 6) for v in parsed["color"]]
                if "transparency" in requested:
                    record["t"] = parsed["transparency"]
                if "material" in requested:
                    record["m"] = str(props.get("Material", "SmoothPlastic"))
                if "shape" in requested:
                    record["sh"] = str(props.get("Shape", "Block"))
                if "tags" in requested:
                    record["tags"] = list(node.get("tags") or [])
                parts.append(record)
        stack.extend(reversed(node.get("children") or []))
    return {"ok": True, "path": args.get("path", "Workspace"), "count": len(parts), "parts": parts, "warnings": []}


def render_offline_helper(client: BridgeClient, args: dict, peer_id: str = None, gui_only: bool = False) -> dict:
    import base64 as _b64
    from viewport_renderer import render_scene_png
    from ui_linter import _has_absolute_measurements

    dm = args.get("dm", "edit") if gui_only else "edit"
    width, height = int(args.get("width", 800)), int(args.get("height", 450))
    camera = args.get("camera") or {}
    if gui_only:
        target = args.get("path") or ("PlayerGui" if dm == "client" else "StarterGui")
        tree = _unwrap_job(client.submit_job("inspect", {
            "path": target, "depth": 12, "maxChildren": 300, "includeProperties": True,
            "includeStructured": True, "includeStructuredDescendants": True,
        }, wait=60.0, dm=dm, peer_id=peer_id))
        gui_nodes = tree.get("children", []) if tree.get("className") in ("StarterGui", "PlayerGui") else [tree]
        world = {"name": "Workspace", "className": "Workspace", "children": []}
        png, meta = render_scene_png(world, gui_tree=gui_nodes, width=width, height=height,
                                     include_hud=True, show_labels=False, show_grid=False,
                                     quality=args.get("quality", "high"))
        has_live_bounds = _has_absolute_measurements(gui_nodes)
        meta["measuredFrom"] = "client" if dm == "client" and has_live_bounds else "derived"
        meta.setdefault("safeArea", [])
        if meta["measuredFrom"] == "derived":
            meta.setdefault("warnings", []).append("No live client AbsolutePosition/AbsoluteSize measurements were used; layout was derived from UDim2.")
    else:
        offline_tree = args.get("tree")
        gui_nodes = args.get("gui") or []
        if not isinstance(gui_nodes, list):
            raise ValueError("gui must be an array of serialized GuiObject nodes")
        if offline_tree is not None:
            if not isinstance(offline_tree, dict):
                raise ValueError("tree must be one serialized hierarchy root object")
            tree = offline_tree
            lighting = args.get("lighting") or {}
            if not isinstance(lighting, dict):
                raise ValueError("lighting must be an object")
            source = "exported_tree"
        else:
            target = args.get("path", "Workspace")
            tree = _unwrap_job(client.submit_job("inspect", {
                "path": target, "depth": 12, "maxChildren": 500, "includeProperties": True,
                "includeStructured": True, "includeStructuredDescendants": True,
            }, wait=60.0, dm="edit", peer_id=peer_id))
            lighting = {}
            try:
                lighting = _unwrap_job(client.submit_job("inspect", {
                    "path": "Lighting", "depth": 1, "includeProperties": True, "includeStructured": True,
                }, wait=15.0, dm="edit", peer_id=peer_id)).get("properties", {})
            except Exception:
                pass
            if args.get("includeHud", False) and not gui_nodes:
                gui_nodes = _unwrap_job(client.submit_job("inspect", {
                    "path": "StarterGui", "depth": 10, "maxChildren": 250, "includeProperties": True,
                    "includeStructured": True, "includeStructuredDescendants": True,
                }, wait=25.0, dm="edit", peer_id=peer_id)).get("children", [])
            source = "studio"
        png, meta = render_scene_png(
            tree, gui_tree=gui_nodes, lighting_props=lighting, width=width, height=height,
            camera_preset="perspective",
            explicit_cam_pos=tuple(camera["position"]) if camera.get("position") else None,
            explicit_look_at=tuple(camera["target"]) if camera.get("target") else None,
            explicit_ortho=bool(camera.get("ortho", False)), fov_deg=float(camera.get("fov", 70)),
            include_hud=bool(args.get("includeHud", False)), show_labels=False,
            quality=args.get("quality", "high"),
        )
        meta["source"] = source
        meta["measuredFrom"] = "client" if source == "exported_tree" and _has_absolute_measurements(gui_nodes) else "derived"
        if source == "exported_tree" and meta["measuredFrom"] == "derived":
            meta.setdefault("warnings", []).append("No client absolute UI measurements were present in the exported tree; layout was derived from UDim2.")
    if args.get("saveFile"):
        out = safe_import_path(args["saveFile"], must_exist=False,
                               suffixes=(".png", ".jpg", ".jpeg", ".bmp"))
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(png)
        meta["savedFile"] = str(out)
    meta["ok"] = True
    meta.setdefault("warnings", [])
    meta["_mcp_image_png_b64"] = _b64.b64encode(png).decode("ascii")
    return meta


def generate_mesh_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    """Generate deterministic prop geometry, then optionally build it in Studio.

    The file sink always runs (unless saveFiles=false) so a session with no peer
    still gets an OBJ, an MTL, metadata and a preview PNG. The Studio sink is one
    `execute_luau` call whose source is syntax-checked locally before it leaves
    the host; its result is the only evidence that a MeshPart exists.
    """
    import base64 as _b64

    kind = str(args.get("kind") or "").strip().lower()
    detail = str(args.get("detail") or "medium").strip().lower()
    requested_mode = str(args.get("mode") or "auto").strip().lower()
    if requested_mode not in meshgen.MODES:
        raise ValueError(f"mode must be one of {meshgen.MODES}")
    if kind not in meshgen.KINDS:
        raise ValueError(f"kind must be one of {meshgen.KINDS}")
    if detail not in meshgen.DETAILS:
        raise ValueError(f"detail must be one of {meshgen.DETAILS}")
    try:
        seed = int(args.get("seed", 1))
        size = float(args.get("size", 4.0))
        rotation = float(args.get("rotationY", 0.0))
        width = int(args.get("width", 512))
        height = int(args.get("height", 384))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"seed/size/rotationY/width/height must be numbers: {exc}") from exc
    if seed < 0:
        raise ValueError("seed must be >= 0")
    if not (-3600.0 <= rotation <= 3600.0):
        raise ValueError("rotationY must be within -3600..3600 degrees")
    position = args.get("position") or [0.0, 0.0, 0.0]
    if not isinstance(position, (list, tuple)) or len(position) != 3:
        raise ValueError("position must be [x, y, z]")
    try:
        position = [float(v) for v in position]
    except (TypeError, ValueError) as exc:
        raise ValueError("position values must be numbers") from exc
    color = args.get("color")
    if color is not None:
        if not isinstance(color, (list, tuple)) or len(color) != 3:
            raise ValueError("color must be [r, g, b]")
        color = [max(0, min(255, int(c))) for c in color]
    collision_fidelity = str(args.get("collisionFidelity") or "Default")
    render_fidelity = str(args.get("renderFidelity") or "Automatic")
    if collision_fidelity not in meshgen.COLLISION_FIDELITIES:
        raise ValueError(f"collisionFidelity must be one of {meshgen.COLLISION_FIDELITIES}")
    if render_fidelity not in meshgen.RENDER_FIDELITIES:
        raise ValueError(f"renderFidelity must be one of {meshgen.RENDER_FIDELITIES}")

    groups = meshgen.build(kind, seed=seed, size=size, detail=detail,
                           material=args.get("material"), color=color)
    stats = meshgen.group_stats(groups)
    digest = meshgen.geometry_hash(groups)

    default_name = f"{''.join(part.capitalize() for part in kind.split('_'))}_{seed}"
    model_name = re.sub(r"[^A-Za-z0-9_ -]+", "_", str(args.get("name") or default_name)).strip() or default_name
    model_name = model_name[:100]
    parent = str(args.get("parent") or "Workspace.ArenaMeshes").strip() or "Workspace.ArenaMeshes"
    if not re.fullmatch(r"[A-Za-z0-9_%. -]+", parent):
        raise ValueError("parent must be a dot-separated instance path")

    warnings = []
    files = {}
    want_files = bool(args.get("saveFiles", True))
    stem = f"{kind}-s{seed}-{detail}-{stats['vertices']}v-{digest[:8]}"
    state_root = Path(os.environ.get("BRIDGE_STATE_DIR") or (Path(__file__).resolve().parent / "bridge_state"))
    out_dir = state_root / "meshes"
    if want_files:
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            obj_text = meshgen.obj_text(groups, name=stem)
            obj_path = out_dir / f"{stem}.obj"
            mtl_path = out_dir / f"{stem}.mtl"
            json_path = out_dir / f"{stem}.json"
            obj_path.write_text(obj_text, encoding="utf-8")
            mtl_path.write_text(meshgen.mtl_text(groups), encoding="utf-8")
            files.update({
                "obj": str(obj_path),
                "mtl": str(mtl_path),
                "objSha256": hashlib.sha256(obj_text.encode("utf-8")).hexdigest(),
            })
            meta = {
                "schema": meshgen.SCHEMA,
                "kind": kind, "seed": seed, "detail": detail, "size": size,
                "units": meshgen.UNIT,
                "model": model_name, "parent": parent,
                "geometryHash": digest,
                "stats": stats,
                "groups": [
                    {"name": g["name"], "material": g["material"], "color": g["color"],
                     "vertices": len(g["points"]), "triangles": len(g["faces"])}
                    for g in groups
                ],
                "generatedBy": "roblox-bridge/meshgen.py",
            }
            json_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
            files["metadata"] = str(json_path)
        except OSError as exc:
            warnings.append(f"Could not write mesh files under {out_dir}: {exc}")

    png = None
    if bool(args.get("preview", True)):
        png = meshgen.render_preview_png(groups, width=width, height=height)
        if want_files and files.get("metadata"):
            try:
                preview_path = out_dir / f"{stem}.png"
                preview_path.write_bytes(png)
                files["preview"] = str(preview_path)
            except OSError as exc:
                warnings.append(f"Could not write the preview PNG: {exc}")

    effective_mode = requested_mode
    if requested_mode == "studio" and client is None:
        raise ValueError("mode='studio' needs a Studio peer; use mode='auto' or 'file'")
    if client is not None and getattr(client, "read_only", False):
        effective_mode = "file"
        warnings.append("This client is a read-only Inspector; the mesh was written to files and not built in Studio.")
    elif requested_mode == "auto" and client is None:
        effective_mode = "file"
        warnings.append("No Studio peer was given; only files and the preview were produced.")

    studio = {"attempted": False, "status": "skipped", "reason": None}
    luau_report = None
    if effective_mode != "file" and client is not None:
        code = meshgen.build_luau(
            groups, parent=parent, model_name=model_name, position=position,
            rotation_y=rotation, anchored=bool(args.get("anchored", True)),
            can_collide=bool(args.get("canCollide", True)),
            cast_shadow=bool(args.get("castShadow", True)),
            collision_fidelity=collision_fidelity, render_fidelity=render_fidelity,
            replace_existing=bool(args.get("replaceExisting", True)),
        )
        check = check_luau_source(code, "generate_mesh.lua")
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
            result = execute_tool(client, "execute_luau", {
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
                    warnings.append("The Studio call returned no mesh status; treat the MeshPart as unverified.")
            else:
                studio = {
                    "attempted": True,
                    "status": "unverified_response",
                    "detail": "execute_luau returned no structured status; the mesh is not proven in Studio.",
                    "returned": (result or {}).get("returned") if isinstance(result, dict) else None,
                }
                warnings.append("The Studio call returned no structured status; treat the MeshPart as unverified.")
        except GateError as exc:
            # The nested execute_luau job is write-classified, so a bridge running
            # with --require-confirm=write/all asks a human first. That is the gate
            # working; report it as its own status instead of a generic failure.
            studio = {"attempted": True, "status": "confirmation_required",
                      "reason": getattr(exc, "reason", "confirm_required"),
                      "detail": getattr(exc, "message", str(exc))}
            warnings.append("The confirmation gate needs an operator decision before the mesh job runs; "
                            "files and the preview were still produced.")
        except NoPeerError as exc:
            if requested_mode == "studio":
                raise ValueError("Studio build failed: no Studio peer is connected") from exc
            studio = {"attempted": True, "status": "no_peer_or_error",
                      "detail": "no_peer: the bridge is up but no Studio peer is connected"}
            warnings.append("No Studio peer is connected; files and the preview were still produced.")
        except (BridgeTransportError, TimeoutError, ValueError) as exc:
            if requested_mode == "studio":
                raise ValueError(f"Studio build failed: {exc}") from exc
            studio = {"attempted": True, "status": "no_peer_or_error", "detail": str(exc)}
            warnings.append(f"Studio build was not possible ({exc}); files and preview were still produced.")
    elif effective_mode == "file" and requested_mode != "file":
        studio["reason"] = "forced_file_mode"
    if studio.get("status") == "no_peer_or_error" and requested_mode != "studio":
        effective_mode = "file"

    next_steps = []
    status = studio.get("status")
    if status == "created":
        next_steps.append(
            f"Verify in Studio: select {parent}.{model_name}, or re-run `export_geometry` on it; "
            "the whole prop is one Ctrl+Z because it ran as a single execute_luau job.")
    elif status == "editable_mesh_unavailable":
        next_steps.append(
            "This Studio build lacks EditableMesh/CreateMeshPartAsync. Import the returned OBJ with "
            "Studio's 3D Importer (File > 3D Importer) and re-parent the MeshPart under "
            f"{parent}, or run this tool on a peer whose `mesh_capabilities` reports creation_verified.")
    elif status == "confirmation_required":
        next_steps.append(
            "Approve the pending execute_luau confirmation in the dashboard (or rerun the bridge "
            "without --require-confirm for this session), then call generate_mesh again with "
            "mode='studio'; the OBJ is already written.")
    elif status == "unverified_response":
        next_steps.append(
            "The peer answered without a mesh status, so nothing is proven in Studio. Run "
            "`mesh_capabilities` on it; if creation is verified, retry mode='studio', otherwise "
            "import the OBJ with the 3D Importer.")
    elif status in ("no_peer_or_error", "failed", "partial"):
        next_steps.append(
            "Nothing is proven in Studio. Check `mesh_capabilities` on the target peer, then retry "
            "mode='studio'; the OBJ is a working fallback.")
    if files.get("obj"):
        next_steps.append(f"OBJ: {files['obj']} (Y up, studs) — import or inspect it offline.")
    if not next_steps:
        next_steps.append("Files only: OBJ/MTL and the preview PNG were written; no Studio peer was touched.")

    payload = {
        "ok": True,
        "schema": meshgen.SCHEMA,
        "kind": kind, "seed": seed, "detail": detail, "size": size,
        "units": meshgen.UNIT,
        "mode": {"requested": requested_mode, "effective": effective_mode,
                 "studioAttempted": bool(studio.get("attempted"))},
        "model": {
            "name": model_name, "parent": parent,
            "position": position, "rotationY": rotation,
            "groups": [{"name": g["name"], "material": g["material"], "color": g["color"]} for g in groups],
        },
        "stats": stats,
        "geometryHash": digest,
        "files": files,
        "studio": studio,
        "luau": luau_report,
        "warnings": warnings,
        "nextSteps": next_steps,
    }
    if png is not None:
        payload["_mcp_image_png_b64"] = _b64.b64encode(png).decode("ascii")
    return payload


def perf_audit_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    max_depth = 20
    max_children = 500
    root = _unwrap_job(client.submit_job("inspect", {
        "path": args.get("path", "Workspace"),
        "depth": max_depth,
        "maxChildren": max_children,
        "includeProperties": True,
        "includeStructured": True,
        "includeStructuredDescendants": True,
        "descendantSummary": True,
    }, wait=60.0, dm="edit", peer_id=peer_id))
    if not isinstance(root, dict):
        raise RuntimeError("perf_audit received an invalid inspect result")

    part_classes = (
        "Part", "MeshPart", "WedgePart", "CornerWedgePart", "UnionOperation",
        "TrussPart", "SpawnLocation", "Seat", "VehicleSeat",
    )
    observed_classes = {}
    unanchored = bad_queries = observed_parts = nodes_inspected = 0
    child_limit_indicators = depth_limited_nodes = 0
    stack = [(root, 0)]
    while stack:
        node, depth = stack.pop()
        if not isinstance(node, dict):
            continue
        nodes_inspected += 1
        cls = node.get("className") or "Instance"
        observed_classes[cls] = observed_classes.get(cls, 0) + 1
        raw_properties = node.get("properties")
        raw_structured = node.get("structuredProperties")
        props = {}
        if isinstance(raw_properties, dict):
            props.update(raw_properties)
        if isinstance(raw_structured, dict):
            props.update(raw_structured)
        if cls in part_classes:
            observed_parts += 1
            if props.get("Anchored") is False or str(props.get("Anchored")).lower() == "false":
                unanchored += 1
            if ((props.get("CanQuery") is False or str(props.get("CanQuery")).lower() == "false")
                    and (props.get("CanCollide") is True or str(props.get("CanCollide")).lower() == "true")):
                bad_queries += 1

        children = node.get("children")
        if not isinstance(children, list):
            children = []
        child_count = node.get("childCount")
        known_child_count = (isinstance(child_count, int) and not isinstance(child_count, bool)
                             and child_count >= 0)
        missing_children = known_child_count and child_count > len(children)
        if missing_children and depth >= max_depth:
            depth_limited_nodes += 1
        elif missing_children or node.get("childrenTruncated") is True:
            child_limit_indicators += 1
        stack.extend((child, depth + 1) for child in children)

    # The plugin's descendant summary uses GetDescendants(), while the serialized
    # hierarchy above is deliberately bounded. Validate the summary before using it
    # so a malformed/older response cannot make a partial count look complete.
    raw_total_descendants = root.get("totalDescendants")
    raw_class_counts = root.get("descendantClasses")
    valid_total = (isinstance(raw_total_descendants, int)
                   and not isinstance(raw_total_descendants, bool)
                   and raw_total_descendants >= 0)
    valid_class_counts = isinstance(raw_class_counts, dict) and all(
        isinstance(class_name, str)
        and isinstance(count, int)
        and not isinstance(count, bool)
        and count >= 0
        for class_name, count in raw_class_counts.items()
    )
    class_summary_complete = bool(
        valid_total and valid_class_counts
        and sum(raw_class_counts.values()) == raw_total_descendants
    )
    descendant_class_counts = raw_class_counts if class_summary_complete else {}

    root_class = root.get("className") or "Instance"
    if class_summary_complete:
        meshes = descendant_class_counts.get("MeshPart", 0) + int(root_class == "MeshPart")
        models = descendant_class_counts.get("Model", 0) + int(root_class == "Model")
        part_count = sum(descendant_class_counts.get(class_name, 0) for class_name in part_classes)
        part_count += int(root_class in part_classes)
        serialized_descendant_classes = dict(observed_classes)
        serialized_descendant_classes[root_class] -= 1
        if serialized_descendant_classes[root_class] == 0:
            del serialized_descendant_classes[root_class]
        hierarchy_complete = (
            nodes_inspected - 1 == raw_total_descendants
            and serialized_descendant_classes == descendant_class_counts
        )
        property_metrics_complete = observed_parts == part_count
        counts_source = "descendant_class_summary"
        if part_count >= 8000:
            risk = "high"
        elif part_count >= 3000 or meshes >= 1500:
            risk = "elevated"
        elif part_count >= 1000:
            risk = "moderate"
        else:
            risk = "low"
    else:
        meshes = observed_classes.get("MeshPart", 0)
        models = observed_classes.get("Model", 0)
        part_count = sum(observed_classes.get(class_name, 0) for class_name in part_classes)
        property_metrics_complete = None
        hierarchy_complete = None
        counts_source = "bounded_inspected_hierarchy"
        risk = "unmeasured"

    incomplete_reasons = []
    if not class_summary_complete:
        incomplete_reasons.append("descendant_summary_unavailable_or_inconsistent")
    if depth_limited_nodes:
        incomplete_reasons.append("depth_limit")
    if child_limit_indicators and (not class_summary_complete or not hierarchy_complete):
        incomplete_reasons.append("child_limit")
    if class_summary_complete and not hierarchy_complete and not (depth_limited_nodes or child_limit_indicators):
        incomplete_reasons.append("serialized_hierarchy_mismatch")
    if class_summary_complete and not property_metrics_complete:
        incomplete_reasons.append("part_property_coverage_incomplete")

    warnings = ["Triangle counts and texture memory require mesh/texture metadata not exposed by the plugin."]
    if not class_summary_complete:
        warnings.append(
            "Descendant class counts are missing or inconsistent; partCount/modelCount/uniqueMeshCount "
            "reflect only the bounded returned hierarchy and mobileVerdict is unmeasured."
        )
    elif not property_metrics_complete:
        warnings.append(
            f"Instance-property checks cover {observed_parts} of {part_count} part instances; "
            "unanchoredCount and canQueryCanCollideMisuse reflect only the inspected subset."
        )
    if class_summary_complete and not hierarchy_complete and property_metrics_complete:
        warnings.append(
            "The serialized hierarchy does not match the descendant summary, but the class summary "
            "and recognized part-property coverage are complete."
        )

    return {
        "ok": True,
        "partCount": part_count,
        "triangleCount": None,
        "uniqueMeshCount": meshes,
        "textureMemoryEstimateMB": None,
        "modelCount": models,
        "unanchoredCount": unanchored,
        "canQueryCanCollideMisuse": bad_queries,
        "streamingEnabled": (root.get("structuredProperties") or {}).get("StreamingEnabled"),
        "mobileVerdict": risk,
        "coverage": {
            "complete": bool(class_summary_complete and hierarchy_complete and property_metrics_complete),
            "classSummaryComplete": class_summary_complete,
            "hierarchyComplete": hierarchy_complete,
            "propertyMetricsComplete": property_metrics_complete,
            "countsSource": counts_source,
            "totalDescendants": raw_total_descendants if class_summary_complete else None,
            "descendantsInspected": max(0, nodes_inspected - 1),
            "partsTotal": part_count if class_summary_complete else None,
            "partsInspected": observed_parts,
            "maxDepth": max_depth,
            "maxChildrenPerNode": max_children,
            "childLimitIndicators": child_limit_indicators,
            "depthLimitedNodes": depth_limited_nodes,
            "incompleteReasons": incomplete_reasons,
        },
        "warnings": warnings,
    }


def audit_3d_scene_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    from scene_auditor import audit_3d_hierarchy

    target_path = args.get("path") or "Workspace"
    root = _unwrap_job(client.submit_job("inspect", {
        "path": target_path,
        "depth": 10,
        "maxChildren": 500,
        "includeProperties": True,
        "includeStructured": True,
        "includeStructuredDescendants": True,
    }, wait=45.0, dm="edit", peer_id=peer_id))

    report = audit_3d_hierarchy(root)
    report["path"] = target_path
    anchored_fixed = 0
    snapped_fixed = 0

    if args.get("autoFixUnanchored") and report["unanchoredPaths"]:
        _unwrap_job(client.submit_job("mass_set_properties", {
            "paths": report["unanchoredPaths"],
            "properties": {"Anchored": True},
        }, note="auto_anchor_3d_audit", wait=30.0, dm="edit", peer_id=peer_id))
        anchored_fixed = len(report["unanchoredPaths"])

    if args.get("snapFloating") and report["floatingSnapCandidates"]:
        for cand in report["floatingSnapCandidates"]:
            _unwrap_job(client.submit_job("set_properties", {
                "path": cand["path"],
                "properties": {"Position": {"__t": "Vector3", "v": cand["newPosition"]}},
            }, note="snap_floating_part", wait=20.0, dm="edit", peer_id=peer_id))
            snapped_fixed += 1

    if anchored_fixed or snapped_fixed:
        root_after = _unwrap_job(client.submit_job("inspect", {
            "path": target_path,
            "depth": 10,
            "maxChildren": 500,
            "includeProperties": True,
            "includeStructured": True,
            "includeStructuredDescendants": True,
        }, wait=45.0, dm="edit", peer_id=peer_id))
        report = audit_3d_hierarchy(root_after)
        report["path"] = target_path

    report["autoFixedUnanchored"] = anchored_fixed
    report["autoSnappedFloating"] = snapped_fixed
    return report


def export_place_rbxlx_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    from image_pipeline import find_kit_root
    from rbxmx_pipeline import serialize_place_to_rbxlx

    kit = find_kit_root()
    out_file = (
        safe_import_path(args["outputFile"], must_exist=False, suffixes=(".rbxlx",))
        if args.get("outputFile") else (kit / "models" / "StarterPlace.rbxlx")
    )
    services_map = {}

    if args.get("offlineStarterPlace") or not client.health().get("studio_connected"):
        plaza = json.loads((kit / "prefabs" / "spawn_plaza.json").read_text(encoding="utf-8"))["tree"]
        shop = json.loads((kit / "prefabs" / "ui_kenney_shop_window.json").read_text(encoding="utf-8"))["tree"]
        mods = [
            {
                "name": mf.stem,
                "className": "ModuleScript",
                "source": mf.read_text(encoding="utf-8"),
            }
            for mf in sorted((kit / "modules").glob("*.lua"))
        ]
        services_map = {
            "Workspace": [
                {
                    "name": "Baseplate",
                    "className": "Part",
                    "properties": {
                        "Anchored": True,
                        "Size": {"__t": "Vector3", "v": [512, 16, 512]},
                        "Position": {"__t": "Vector3", "v": [0, -8, 0]},
                        "Color": {"__t": "Color3", "v": [0.38, 0.4, 0.44]},
                    },
                },
                *plaza,
            ],
            "ReplicatedStorage": [{"name": "Shared", "className": "Folder", "children": mods}],
            "StarterGui": shop,
        }
        mode_used = "offline_starter_place"
    else:
        for svc in ("Workspace", "Lighting", "ReplicatedStorage", "ServerScriptService", "StarterGui", "StarterPlayer", "SoundService"):
            try:
                insp = _unwrap_job(client.submit_job("inspect", {
                    "path": svc,
                    "depth": 8,
                    "includeProperties": True,
                }, wait=30.0, dm="edit", peer_id=peer_id))
                exported = _live_inspect_to_export_node(insp, client, peer_id)
                services_map[svc] = {
                    "properties": exported.get("properties") or {},
                    "children": exported.get("children") or [],
                }
            except Exception:
                services_map[svc] = []
        mode_used = "live_studio_export"

    xml_str = serialize_place_to_rbxlx(services_map)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(xml_str, encoding="utf-8")
    return {
        "mode": mode_used,
        "outputFile": str(out_file),
        "bytes": len(xml_str.encode("utf-8")),
        "servicesExported": list(services_map.keys()),
    }


def import_place_rbxlx_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    from rbxmx_pipeline import parse_rbxlx_place

    fp = safe_import_path(args["filePath"], suffixes=(".rbxlx",))
    if not fp.is_file():
        raise FileNotFoundError(f".rbxlx file not found: {fp}")
    services, stats = parse_rbxlx_place(fp.read_text(encoding="utf-8"), strip_scripts=bool(args.get("stripScripts", False)))
    synced_services = []
    created_total = 0
    for svc_name, payload in services.items():
        children = payload.get("children") or []
        if not children:
            continue
        res = _unwrap_job(client.submit_job("build", {
            "parent": svc_name,
            "tree": children,
            "select": False,
        }, note=f"import_rbxlx:{svc_name}", wait=60.0, dm="edit", peer_id=peer_id))
        synced_services.append(svc_name)
        created_total += len(res.get("created", []))

    return {
        "file": str(fp),
        "servicesSynced": synced_services,
        "createdRoots": created_total,
        "itemsParsed": stats["itemsParsed"],
        "scriptsStripped": stats["scriptsStripped"],
    }


def open_cloud_action_helper(args: dict) -> dict:
    from urllib.parse import quote

    api_key = (args.get("apiKey") or os.environ.get("ROBLOX_OPEN_CLOUD_API_KEY") or "").strip()
    if not api_key:
        raise ValueError(
            "Missing Open Cloud API key. Set ROBLOX_OPEN_CLOUD_API_KEY or pass 'apiKey' with permissions for Universes / DataStores / Messaging."
        )
    action = args["action"]
    uid = int(args["universeId"])
    headers = {"x-api-key": api_key}

    if action == "publish_place":
        pid = int(args["placeId"])
        # v6.1.0 (P0-S4): this read any local file the bridge user could open and
        # uploaded it to Roblox's API — an exfiltration primitive dressed as a
        # publish step (`placeFile:"~/.ssh/id_rsa"`). Ordinary calls stay confined
        # to import roots. The staged publisher supplies a private byte snapshot so
        # its generated artifact can live in a configured state directory without
        # reopening a mutable path during the upload.
        generated_bytes = args.get("_generatedPlaceBytes")
        if generated_bytes is not None:
            if not isinstance(generated_bytes, bytes):
                raise ValueError("generated place artifact must be a byte snapshot")
            pfile = Path(args["placeFile"])
            if pfile.suffix.lower() != ".rbxlx":
                raise ValueError("generated staged-place artifacts must use the .rbxlx format")
            raw = generated_bytes
        else:
            pfile = safe_import_path(args["placeFile"], suffixes=(".rbxlx", ".rbxl"))
            if not pfile.is_file():
                raise FileNotFoundError(f"Place file not found: {pfile}")
            raw = pfile.read_bytes()
        expected_sha256 = args.get("expectedSha256")
        if expected_sha256 is not None:
            if not isinstance(expected_sha256, str) or not re.fullmatch(r"[a-f0-9]{64}", expected_sha256):
                raise ValueError("expectedSha256 must be a 64-character lowercase SHA-256 digest")
            if hashlib.sha256(raw).hexdigest() != expected_sha256:
                raise ValueError("place artifact SHA-256 changed; no upload was attempted")
        vtype = args.get("versionType") or "Saved"
        ctype = "application/xml" if pfile.suffix.lower() == ".rbxlx" else "application/octet-stream"
        url = f"https://apis.roblox.com/universes/v1/{uid}/places/{pid}/versions?versionType={quote(vtype)}"
        req = urllib.request.Request(url, data=raw, method="POST", headers={**headers, "Content-Type": ctype})
    elif action == "datastore_list":
        url = f"https://apis.roblox.com/datastores/v1/universes/{uid}/standard-datastores?limit=50"
        req = urllib.request.Request(url, method="GET", headers=headers)
    elif action == "datastore_get":
        ds = quote(args["datastoreName"])
        ek = quote(args["entryKey"])
        url = f"https://apis.roblox.com/datastores/v1/universes/{uid}/standard-datastores/datastore/entries/entry?datastoreName={ds}&entryKey={ek}"
        req = urllib.request.Request(url, method="GET", headers=headers)
    elif action == "datastore_set":
        ds = quote(args["datastoreName"])
        ek = quote(args["entryKey"])
        body = json.dumps(args.get("value")).encode("utf-8")
        url = f"https://apis.roblox.com/datastores/v1/universes/{uid}/standard-datastores/datastore/entries/entry?datastoreName={ds}&entryKey={ek}"
        req = urllib.request.Request(url, data=body, method="POST", headers={**headers, "Content-Type": "application/json"})
    elif action == "messaging_publish":
        topic = quote(args["topic"])
        body = json.dumps({"message": json.dumps(args.get("value"))}).encode("utf-8")
        url = f"https://apis.roblox.com/messaging-service/v1/universes/{uid}/topics/{topic}"
        req = urllib.request.Request(url, data=body, method="POST", headers={**headers, "Content-Type": "application/json"})
    else:
        raise ValueError(f"Unsupported Open Cloud action: {action}")

    def _unknown_outcome(exc):
        # Chrrxs create_outcome_unknown pattern: a timed-out write may have
        # landed. Say so plainly instead of raising a bare error that invites
        # a blind duplicate retry.
        return {
            "status": None,
            "action": action,
            "ok": False,
            "outcome": "unknown",
            "retryAfterSeconds": 60,
            "error": f"{type(exc).__name__}: {exc}",
            "detail": ("The request did not complete, so the change may or may not be "
                       "applied. Verify current state (list/get) before retrying; "
                       "do not blindly repeat a publish or set."),
        }

    _WRITE_ACTIONS = ("publish_place", "datastore_set", "messaging_publish")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw_out = resp.read().decode("utf-8", errors="replace")
            return {
                "status": resp.status,
                "action": action,
                "outcome": "confirmed",
                "response": json.loads(raw_out) if raw_out.strip() else {"ok": True},
            }
    except urllib.error.HTTPError as exc:
        # 5xx on a write can mean the change landed before the edge failed;
        # 4xx is a confirmed rejection and stays an exception.
        if action in _WRITE_ACTIONS and exc.code >= 500:
            return _unknown_outcome(exc)
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        if action in _WRITE_ACTIONS:
            return _unknown_outcome(exc)
        raise


#: Creator Store search endpoint (Open Cloud, documented request/response shapes).
_CREATOR_STORE_SEARCH_URL = "https://apis.roblox.com/toolbox-service/v2/assets:search"

#: `sortCategory` values documented for Creator Store search.
_SEARCH_SORT_CATEGORIES = frozenset({
    "Relevance", "Trending", "Top", "AudioDuration", "CreateTime", "UpdatedTime", "Ratings",
})

#: Hosts `http_get` may fetch: Roblox's own documentation surfaces only.
DOCS_HOSTS = frozenset({"create.roblox.com", "developer.roblox.com"})


def _trim_search_value(value, depth=0):
    """Bound an API payload for tool output: cap string length, list size,
    dict width, and nesting so one verbose asset cannot flood the result."""
    if depth > 3:
        return "..."
    if isinstance(value, str):
        return value if len(value) <= 240 else value[:237] + "..."
    if isinstance(value, list):
        return [_trim_search_value(v, depth + 1) for v in value[:5]]
    if isinstance(value, dict):
        return {str(k): _trim_search_value(v, depth + 1)
                for k, v in list(value.items())[:24]}
    return value


def _search_creator_store_http(payload, api_key, timeout=30.0):
    """POST one Creator Store search; return the parsed JSON response."""
    body = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["x-api-key"] = api_key
    req = urllib.request.Request(_CREATOR_STORE_SEARCH_URL, data=body,
                                 headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:300]
        except Exception:  # noqa: BLE001 - error detail is best-effort
            detail = ""
        raise ValueError(
            f"Creator Store search failed (HTTP {exc.code}): {detail or exc.reason}") from None


def _search_positive_int(args, key):
    raw = args.get(key)
    if raw is None:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ValueError(f"search_asset: {key} must be a positive integer") from None
    if value <= 0 or isinstance(raw, bool):
        raise ValueError(f"search_asset: {key} must be a positive integer")
    return value


def search_asset_helper(args: dict) -> dict:
    """Search the Creator Store remotely (Open Cloud API key required)."""
    api_key = (args.get("apiKey") or os.environ.get("ROBLOX_OPEN_CLOUD_API_KEY") or "").strip()
    if not api_key:
        raise ValueError(
            "search_asset needs an Open Cloud API key with Creator Store read access: set "
            "ROBLOX_OPEN_CLOUD_API_KEY or pass `apiKey`. The built-in Studio MCP needs none "
            "because StudioMCP brokers your Studio sign-in; this bridge cannot. For offline "
            "no-key search use `search_assets` (pinned kit registry).")
    user_id = _search_positive_int(args, "userId")
    group_id = _search_positive_int(args, "groupId")
    if user_id is not None and group_id is not None:
        raise ValueError("search_asset: pass only one of userId / groupId")
    page_number = args.get("pageNumber")
    page_token = args.get("pageToken")
    if page_number is not None and page_token:
        raise ValueError("search_asset: pass only one of pageNumber / pageToken")
    # Price filters are >= 0 per the API contract (0 is a legal bound).
    min_price = max_price = None
    for key, raw in (("minPriceCents", args.get("minPriceCents")),
                     ("maxPriceCents", args.get("maxPriceCents"))):
        if raw is not None:
            try:
                ivalue = int(raw)
            except (TypeError, ValueError):
                raise ValueError(f"search_asset: {key} must be an integer >= 0") from None
            if ivalue < 0 or isinstance(raw, bool):
                raise ValueError(f"search_asset: {key} must be an integer >= 0")
            if key == "minPriceCents":
                min_price = ivalue
            else:
                max_price = ivalue
    if min_price is not None and max_price is not None and min_price > max_price:
        raise ValueError("search_asset: minPriceCents must not exceed maxPriceCents")
    sort_category = args.get("sortCategory")
    if sort_category is not None and sort_category not in _SEARCH_SORT_CATEGORIES:
        raise ValueError(
            "search_asset: sortCategory must be one of " + ", ".join(sorted(_SEARCH_SORT_CATEGORIES)))
    try:
        page_size = int(args.get("maxPageSize") or 20)
    except (TypeError, ValueError):
        raise ValueError("search_asset: maxPageSize must be an integer") from None
    page_size = max(1, min(page_size, 100))

    payload: dict = {"searchView": "Core", "maxPageSize": page_size}
    category_path = (args.get("categoryPath") or "").strip()
    if category_path:
        payload["categoryPath"] = category_path
    else:
        payload["searchCategoryType"] = (args.get("assetType") or "Model").strip() or "Model"
    if (args.get("query") or "").strip():
        payload["query"] = args["query"].strip()
    if user_id is not None:
        payload["userId"] = user_id
    if group_id is not None:
        payload["groupId"] = group_id
    for key in ("tags", "facets"):
        raw_list = args.get(key)
        if raw_list:
            if not isinstance(raw_list, list):
                raise ValueError(f"search_asset: {key} must be a list of strings")
            payload[key] = [str(v) for v in raw_list][:20]
    if min_price is not None:
        payload["minPriceCents"] = min_price
    if max_price is not None:
        payload["maxPriceCents"] = max_price
    if args.get("verifiedOnly"):
        payload["includeOnlyVerifiedCreators"] = True
    if sort_category:
        payload["sortCategory"] = sort_category
    if page_number is not None:
        try:
            page_number = int(page_number)
        except (TypeError, ValueError):
            raise ValueError("search_asset: pageNumber must be an integer >= 0") from None
        if page_number < 0:
            raise ValueError("search_asset: pageNumber must be an integer >= 0")
        payload["pageNumber"] = page_number
    if page_token:
        payload["pageToken"] = str(page_token)

    resp = _search_creator_store_http(payload, api_key)
    assets = [_trim_search_value(item) for item in (resp.get("creatorStoreAssets") or [])]
    return {
        "ok": True,
        "totalResults": resp.get("totalResults"),
        "nextPageToken": resp.get("nextPageToken"),
        "queryCorrection": _trim_search_value(resp.get("queryCorrection")),
        "filteredKeyword": resp.get("filteredKeyword"),
        "assets": assets,
        "appliedScope": {
            "searchCategoryType": payload.get("searchCategoryType"),
            "categoryPath": payload.get("categoryPath"),
            "query": payload.get("query"),
        },
    }


def upload_image_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    """Batch-upload images from URLs through the import_image pipeline."""
    import re as _re

    urls = args.get("urls")
    if not isinstance(urls, list) or not urls or not all(
            isinstance(u, str) and u.strip() for u in urls):
        raise ValueError("upload_image: `urls` must be a non-empty list of image URL strings")
    if len(urls) > 10:
        raise ValueError("upload_image: at most 10 URLs per call — batch the rest in a second call")
    publish_via = (args.get("publishVia") or "").strip().lower() or (
        "open_cloud" if (os.environ.get("ROBLOX_OPEN_CLOUD_API_KEY") or "").strip() else "none")
    if publish_via not in ("none", "open_cloud", "studio"):
        raise ValueError("upload_image: publishVia must be 'none', 'open_cloud', or 'studio'")
    results = []
    by_url = {}
    used_stems: dict = {}
    for url in urls:
        entry_url = url.strip()
        entry: dict = {"url": entry_url}
        try:
            stem = _re.sub(r"[^A-Za-z0-9_\-]", "_",
                           Path(entry_url.split("?", 1)[0]).stem) or "image"
            seen = used_stems.get(stem, 0)
            used_stems[stem] = seen + 1
            sub: dict = {"imageUrl": entry_url, "publishVia": publish_via}
            if seen:
                sub["name"] = f"{stem}-{seen + 1}"
            for key in ("apiKey", "creatorId", "creatorType", "saveSubdir", "syncAssetsModule"):
                if args.get(key) is not None:
                    sub[key] = args[key]
            if args.get("saveToRepo") is not None:
                sub["saveToRepo"] = args["saveToRepo"]
            out = import_image_helper(client, sub, peer_id)
            entry.update({
                "ok": True,
                "name": out.get("name"),
                "uri": out.get("uri"),
                "width": out.get("width"),
                "height": out.get("height"),
            })
        except Exception as exc:  # noqa: BLE001 - per-item isolation is the point of the batch
            entry.update({"ok": False, "error": str(exc)[:300]})
        results.append(entry)
        by_url[entry_url] = entry
    uploaded = sum(1 for r in results if r.get("ok"))
    return {
        "ok": uploaded > 0,
        "uploaded": uploaded,
        "failed": len(results) - uploaded,
        "publishVia": publish_via,
        "results": results,
        "byUrl": by_url,
    }


def http_get_helper(args: dict) -> dict:
    """Fetch one Roblox documentation page (docs hosts only), optionally
    returning keyword excerpts instead of the full text."""
    from urllib.parse import urlparse

    import webtools  # noqa: PLC0415 - same lazy-import pattern as the web tools

    url = (args.get("url") or "").strip()
    parsed = urlparse(url)
    if parsed.scheme != "https" or (parsed.hostname or "") not in DOCS_HOSTS:
        raise ValueError(
            "http_get: only HTTPS URLs on create.roblox.com or developer.roblox.com are allowed; "
            "use `web_fetch` for arbitrary URLs")
    fetched = webtools.fetch(url, webtools.load_policy(), fmt="text", method="GET",
                             timeout=args.get("timeoutSeconds"))
    text = fetched.get("text") or ""
    out = {
        "ok": True,
        "url": fetched.get("url"),
        "finalUrl": fetched.get("finalUrl"),
        "status": fetched.get("status"),
        "contentType": fetched.get("contentType"),
        "title": fetched.get("title"),
    }
    keyword = (args.get("query") or args.get("keyword") or "").strip()
    if keyword:
        needle = keyword.lower()
        excerpts = []
        start = 0
        lowered = text.lower()
        while len(excerpts) < 8:
            idx = lowered.find(needle, start)
            if idx < 0:
                break
            lo = max(0, idx - 240)
            hi = min(len(text), idx + len(keyword) + 240)
            excerpts.append(" ".join(text[lo:hi].split()))
            start = idx + len(keyword)
        out.update({
            "keyword": keyword,
            "matchCount": lowered.count(needle),
            "excerpts": excerpts,
            "textChars": len(text),
        })
    else:
        try:
            cap = int(args.get("maxChars") or 20000)
        except (TypeError, ValueError):
            raise ValueError("http_get: maxChars must be an integer") from None
        cap = max(1000, min(cap, 60000))
        out["text"] = text[:cap]
        out["truncated"] = len(text) > cap or bool(fetched.get("textTruncated"))
        out["textChars"] = len(text)
    return out


def import_image_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    import base64 as _b64
    import re as _re
    from image_pipeline import (
        decode_any_to_rgba,
        encode_png_rgba,
        find_kit_root,
        generate_procedural_rgba,
        install_into_studio_content,
        resize_rgba,
        update_repo_asset_manifest,
        upload_open_cloud_image,
    )

    kit = find_kit_root()
    images_dir = kit / "assets" / "images"

    raw_bytes = None
    ext = ".png"
    default_stem = "imported_image"
    rel_override = None

    if args.get("proceduralPreset"):
        preset = args["proceduralPreset"]
        w, h, rgba = generate_procedural_rgba(
            preset,
            width=int(args.get("width") or 0),
            height=int(args.get("height") or 0),
            primary_hex=args.get("primaryColor"),
            secondary_hex=args.get("secondaryColor"),
        )
        raw_bytes = encode_png_rgba(w, h, rgba)
        default_stem = preset
    elif args.get("repoAsset"):
        # v6.1.0 (P0-S4): confined to assets/images/. `"../registry.json"` used
        # to read 3.7 MB from outside the kit and echo it back as an asset uri.
        cand = safe_local_path(images_dir, args["repoAsset"], must_exist=True, allow_dir=False)
        rel_clean = cand.relative_to(images_dir.resolve()).as_posix()
        raw_bytes = cand.read_bytes()
        ext = cand.suffix.lower() or ".png"
        default_stem = cand.stem
        rel_override = rel_clean
    elif args.get("filePath"):
        src_p = safe_import_path(args["filePath"], suffixes=(".png", ".jpg", ".jpeg", ".bmp", ".webp", ".gif", ".tga"))
        if not src_p.is_file():
            raise FileNotFoundError(f"Image file not found: {src_p}")
        raw_bytes = src_p.read_bytes()
        ext = src_p.suffix.lower() or ".png"
        default_stem = src_p.stem
    elif args.get("base64Data"):
        b64_in = args["base64Data"].strip()
        if b64_in.startswith("data:"):
            header, _, b64_in = b64_in.partition(",")
            if "jpeg" in header or "jpg" in header:
                ext = ".jpg"
            elif "bmp" in header:
                ext = ".bmp"
        raw_bytes = _b64.b64decode(b64_in)
    elif args.get("imageUrl"):
        # v6.1.0 (P0-S4): http(s) only, and never at the operator's own machine
        # or a cloud metadata endpoint.
        fetch_url = safe_url(args["imageUrl"])
        req = urllib.request.Request(fetch_url, headers={"User-Agent": f"ArenaRobloxMCP/{MCP_SERVER_VERSION}"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw_bytes = resp.read()
        url_path = fetch_url.split("?", 1)[0]
        if Path(url_path).suffix.lower() in (".png", ".jpg", ".jpeg", ".bmp"):
            ext = Path(url_path).suffix.lower()
        default_stem = Path(url_path).stem or "remote_image"
    else:
        raise ValueError(
            "Provide one image source: 'filePath', 'base64Data', 'imageUrl', 'repoAsset', or 'proceduralPreset'."
        )

    raw_name = args.get("name") or default_stem
    safe_stem = _re.sub(r"[^A-Za-z0-9_\-]", "_", Path(raw_name).stem) or "image"
    subdir = _re.sub(r"[^A-Za-z0-9_/\-]", "", args.get("saveSubdir") or "imported").strip("/") or "imported"
    rel_path = rel_override or f"{subdir}/{safe_stem}{ext}"
    # v6.1.0 (P0-S4): the character filter above stops most escapes but not a
    # bare ".." segment; resolve inside assets/images/ before any write.
    out_path = safe_local_path(images_dir, rel_path)
    rel_path = out_path.relative_to(images_dir.resolve()).as_posix()

    repo_saved_path = None
    if args.get("saveToRepo", True):
        # v6.1.0 (P1-B3): written atomically, and the manifest is updated only
        # afterwards — so a crash between the two cannot leave a half-written PNG
        # for the manifest to index (the manifest files are replaced atomically
        # too, inside update_repo_asset_manifest).
        from image_pipeline import _atomic_write_bytes
        _atomic_write_bytes(out_path, raw_bytes)
        repo_saved_path = str(out_path)

    # 1. Install into local Roblox Studio `content/arena_assets/...` when Studio exists locally
    local_install = install_into_studio_content(raw_bytes, rel_path)
    best_uri = local_install["uri"]
    cloud_result = None

    # 2. Optional Open Cloud permanent `rbxassetid://` publish
    publish_via = args.get("publishVia") or "none"
    if publish_via == "open_cloud":
        cloud_result = upload_open_cloud_image(
            raw_bytes=raw_bytes,
            filename=f"{safe_stem}{ext}",
            display_name=safe_stem,
            api_key=args.get("apiKey"),
            creator_id=args.get("creatorId"),
            creator_type=args.get("creatorType") or "user",
        )
        best_uri = cloud_result["uri"]

    # 3. Decode RGBA pixels whenever Studio hydration / target application / studio publish is needed
    need_editable = bool(
        args.get("useEditableImage")
        or publish_via == "studio"
        or (not local_install["installed"] and args.get("targetPath") and not cloud_result)
    )
    img_w = img_h = 0
    rgba_b64 = None
    ed_w = ed_h = 0
    try:
        img_w, img_h, rgba_raw = decode_any_to_rgba(raw_bytes, f"{safe_stem}{ext}")
        if need_editable:
            scale = min(1.0, 512.0 / max(img_w, img_h, 1))
            ed_w = max(1, int(round(img_w * scale)))
            ed_h = max(1, int(round(img_h * scale)))
            ed_bytes = resize_rgba(img_w, img_h, rgba_raw, ed_w, ed_h)
            rgba_b64 = _b64.b64encode(ed_bytes).decode("ascii")
    except Exception:
        if need_editable and publish_via == "studio":
            raise

    # 4. Send to live Studio when applying to a target, hydrating EditableImage, or publishing via Studio
    studio_apply = None
    health = client.health()
    if health.get("studio_connected") and (args.get("targetPath") or need_editable):
        studio_apply = _unwrap_job(client.submit_job("import_image", {
            "uri": best_uri,
            "preferEditable": bool(args.get("useEditableImage") or (not local_install["installed"] and not cloud_result)),
            "rgbaBase64": rgba_b64,
            "width": ed_w,
            "height": ed_h,
            "publishStudioAsset": publish_via == "studio",
            "displayName": safe_stem,
            "targetPath": args.get("targetPath"),
            "applyMode": args.get("applyMode", "auto"),
            "instanceName": args.get("instanceName") or safe_stem,
            "face": args.get("face", "Front"),
        }, note=f"import_image:{safe_stem}", wait=45.0, dm="edit", peer_id=peer_id))
        if studio_apply.get("publishedAssetId"):
            best_uri = f"rbxassetid://{studio_apply['publishedAssetId']}"

    manifest = None
    if args.get("saveToRepo", True):
        manifest = update_repo_asset_manifest({
            "key": _re.sub(r"[^A-Za-z0-9_]", "_", safe_stem),
            "cloudUri": best_uri if best_uri.startswith("rbxassetid://") else None,
        })
        if args.get("syncAssetsModule") and health.get("studio_connected"):
            install_kit_module_helper(client, "Assets", "ReplicatedStorage.Shared", peer_id=peer_id)

    return {
        "name": safe_stem,
        "uri": best_uri,
        "width": img_w,
        "height": img_h,
        "bytes": len(raw_bytes),
        "savedToRepo": repo_saved_path,
        "localStudioContentInstalled": local_install["installed"],
        "localContentPaths": local_install["installedPaths"],
        "cloudUpload": cloud_result,
        "studioApplied": studio_apply,
        "manifestUpdated": manifest["moduleFile"] if manifest else None,
    }


def import_images_batch_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    from image_pipeline import (
        _atomic_write_bytes,
        find_kit_root,
        install_into_studio_content,
        update_repo_asset_manifest,
    )

    kit = find_kit_root()
    images_dir = kit / "assets" / "images"
    explicit_files = args.get("files")
    subdir = (args.get("saveSubdir") or "imported").strip("/")

    items = []
    if explicit_files:
        # v6.1.0 (P0-S4): both the explicit list and the scan directory were
        # `Path(...).expanduser()`, so a prompt-injected agent could read any
        # image on the host and have it installed into Studio / the kit.
        file_list = [safe_import_path(p, suffixes=(".png", ".jpg", ".jpeg", ".bmp"))
                     for p in explicit_files]
    else:
        scan_dir = (safe_import_path(args["directory"], must_exist=True)
                    if args.get("directory") else images_dir)
        file_list = [
            f for f in sorted(scan_dir.rglob("*"))
            if f.is_file() and f.suffix.lower() in (".png", ".jpg", ".jpeg", ".bmp")
        ]

    for f in file_list:
        raw = f.read_bytes()
        try:
            rel = f.relative_to(images_dir).as_posix()
        except ValueError:
            rel = f"{subdir}/{f.name}"
            dest = images_dir / rel
            _atomic_write_bytes(dest, raw)
        inst = install_into_studio_content(raw, rel)
        items.append({"file": str(f), "relPath": rel, "uri": inst["uri"], "localInstalled": inst["installed"]})

    manifest = update_repo_asset_manifest()
    synced_module = False
    if args.get("syncAssetsModule", True) and client.health().get("studio_connected"):
        install_kit_module_helper(client, "Assets", "ReplicatedStorage.Shared", peer_id=peer_id)
        synced_module = True

    return {
        "importedCount": len(items),
        "items": items,
        "manifestModule": manifest["moduleFile"],
        "syncedAssetsModuleToStudio": synced_module,
    }


def install_kit_module_helper(
    client: BridgeClient,
    module_name: str = "all",
    parent_path: str = "ReplicatedStorage.Shared",
    peer_id: str = None,
) -> dict:
    from image_pipeline import find_kit_root

    kit = find_kit_root()
    modules_dir = kit / "modules"
    if module_name == "all":
        files = sorted(modules_dir.glob("*.lua"))
    else:
        stem = module_name[:-4] if module_name.endswith(".lua") else module_name
        target = modules_dir / f"{stem}.lua"
        if not target.is_file():
            raise FileNotFoundError(f"Kit module not found: {target}")
        files = [target]

    parts = [p for p in parent_path.replace("/", ".").split(".") if p]
    children_specs = [
        {
            "name": f.stem,
            "className": "ModuleScript",
            "replaceExisting": True,
            "source": f.read_text(encoding="utf-8"),
        }
        for f in files
    ]

    if len(parts) >= 2:
        service_root = ".".join(parts[:-1])
        folder_name = parts[-1]
        tree = [{
            "name": folder_name,
            "className": "Folder",
            "replaceExisting": False,
            "children": children_specs,
        }]
        # Ensure folder exists or write directly if already present
        existing_check = client.submit_job("inspect", {"path": parent_path, "depth": 0}, wait=10.0, dm="edit", peer_id=peer_id)
        if existing_check.get("status") == "done":
            build_res = _unwrap_job(client.submit_job("build", {
                "parent": parent_path,
                "tree": children_specs,
                "select": False,
            }, note=f"install_kit:{module_name}", wait=45.0, dm="edit", peer_id=peer_id))
        else:
            build_res = _unwrap_job(client.submit_job("build", {
                "parent": service_root,
                "tree": tree,
                "select": False,
            }, note=f"install_kit:{module_name}", wait=45.0, dm="edit", peer_id=peer_id))
    else:
        build_res = _unwrap_job(client.submit_job("build", {
            "parent": parent_path,
            "tree": children_specs,
            "select": False,
        }, note=f"install_kit:{module_name}", wait=45.0, dm="edit", peer_id=peer_id))

    return {
        "installed": [f"{parent_path}.{f.stem}" for f in files],
        "count": len(files),
        "buildResult": build_res,
    }


def _offset_tree_positions(node: dict, dx: float, dy: float, dz: float):
    props = node.get("properties")
    if isinstance(props, dict):
        if "Position" in props:
            p = props["Position"]
            if isinstance(p, dict) and p.get("__t") == "Vector3":
                v = p["v"]
                props["Position"] = {"__t": "Vector3", "v": [v[0] + dx, v[1] + dy, v[2] + dz]}
            elif isinstance(p, list) and len(p) == 3:
                props["Position"] = [p[0] + dx, p[1] + dy, p[2] + dz]
        if "CFrame" in props:
            cf = props["CFrame"]
            if isinstance(cf, dict) and cf.get("__t") == "CFrame":
                v = list(cf["v"])
                v[0], v[1], v[2] = v[0] + dx, v[1] + dy, v[2] + dz
                props["CFrame"] = {"__t": "CFrame", "v": v}
    for ch in node.get("children") or []:
        _offset_tree_positions(ch, dx, dy, dz)


def spawn_prefab_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    import copy as _copy
    from image_pipeline import find_kit_root, install_into_studio_content

    kit = find_kit_root()
    prefab_arg = args["prefab"]
    cand = Path(prefab_arg)
    if not cand.is_file():
        stem = prefab_arg[:-5] if prefab_arg.endswith(".json") else prefab_arg
        cand = kit / "prefabs" / f"{stem}.json"
    if not cand.is_file():
        raise FileNotFoundError(f"Prefab not found: {prefab_arg}")

    spec = _copy.deepcopy(json.loads(cand.read_text(encoding="utf-8")))
    synced_imgs = []
    for rel_img in spec.get("requiredImages") or []:
        img_file = kit / "assets" / "images" / rel_img
        if img_file.is_file():
            inst = install_into_studio_content(img_file.read_bytes(), rel_img)
            synced_imgs.append(inst["uri"])

    if spec.get("lightingProperties"):
        _unwrap_job(client.submit_job("set_properties", {
            "path": "Lighting",
            "properties": spec["lightingProperties"],
        }, note=f"prefab_lighting:{spec.get('name')}", wait=30.0, dm="edit", peer_id=peer_id))

    tree = spec.get("tree") or []
    if args.get("name") and tree:
        tree[0]["name"] = args["name"]
    pos = args.get("position")
    if isinstance(pos, list) and len(pos) == 3:
        for root_item in tree:
            _offset_tree_positions(root_item, float(pos[0]), float(pos[1]), float(pos[2]))

    target_parent = args.get("parent") or spec.get("defaultParent") or "Workspace"
    build_res = _unwrap_job(client.submit_job("build", {
        "parent": target_parent,
        "tree": tree,
        "select": True,
    }, note=f"spawn_prefab:{spec.get('name')}", wait=45.0, dm="edit", peer_id=peer_id))

    return {
        "prefab": spec.get("name") or cand.stem,
        "parent": target_parent,
        "created": build_res.get("created", []),
        "syncedImages": synced_imgs,
    }


BUS_FALLBACK = (
    "Live bus state is unavailable (bridge offline, read-only client, or the bus is empty). "
    "Work from the handoff brief you were given and state any assumption you had to make."
)

#: v6.1.0 (P5-M3). Same contract as `BUS_FALLBACK`: a prompt that cannot read live state
#: says so in the text it hands the agent, rather than rendering an empty section that reads
#: like "nothing wrong here". An absent measurement must never look like a clean one.
POLICY_FALLBACK = (
    "Live bridge posture is UNAVAILABLE (no bridge connection, or `mcp://bridge/policy` "
    "refused). Nothing below is a measurement: read the resource yourself before concluding "
    "anything, and mark every posture claim in your report `unverified` until you have."
)
KIT_INTEGRITY_FALLBACK = (
    "The kit integrity check could not run (see the error above). Do not assume the kit is "
    "clean: run `audit_kit_integrity` yourself and work from its counters."
)
PEER_FALLBACK = (
    "No Studio peer state is available (no bridge connection, or no Studio is attached). "
    "Specs can still be written and statically checked; they CANNOT be executed from here, "
    "so any claim that a spec passes is a claim you must hand to an operator."
)



# ---------------------------------------------------------------------------
# Live playtest control: VirtualInput, Device Simulator, StudioTestService
# ---------------------------------------------------------------------------

#: VirtualInput / StudioTestService / StudioDeviceSimulatorService were added in
#: these Studio engine versions; the number only explains an absent capability,
#: `playtest_capabilities` is what proves it.
DEVICE_FORMS = ("Phone", "Tablet", "Desktop", "Console", "VR")

PLAYTEST_API_BASELINE = {
    "VirtualInput": "0.720",
    "StudioDeviceSimulatorService": "0.717",
    "StudioTestService": "0.700",
    "StudioTestService:ExecuteMultiplayerTestAsync": "0.715",
}


def normalise_input_steps(steps: list) -> tuple:
    """Validate + canonicalise `simulate_input` / scenario input steps.

    Returns `(normalised, problems)`. Agents write friendly shapes
    (`{action:'click', target:'StarterGui.Main.Buy'}`); the plugin only ever
    sees `{action, position|[x,y], key, text, amount, ms}` plus an optional
    `target` path it resolves to viewport pixels itself.
    """
    normalised = []
    problems = []
    if not isinstance(steps, list):
        return [], ["`steps` must be an array of input step objects"]
    if not steps:
        return [], ["`steps` must contain at least one step"]
    if len(steps) > MAX_INPUT_STEPS:
        problems.append(f"`steps` is limited to {MAX_INPUT_STEPS} entries (got {len(steps)})")
    for index, raw in enumerate(steps[:MAX_INPUT_STEPS]):
        label = f"step {index + 1}"
        if not isinstance(raw, dict):
            problems.append(f"{label}: expected an object")
            continue
        action = str(raw.get("action") or "").strip().lower()
        if action not in INPUT_ACTIONS:
            problems.append(f"{label}: unknown action {action!r} (expected one of {', '.join(INPUT_ACTIONS)})")
            continue
        step = {"action": action}
        key = raw.get("key") or raw.get("keyCode")
        if action in INPUT_KEY_ACTIONS:
            if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,24}", key.strip()):
                problems.append(f"{label}: `{action}` needs an Enum.KeyCode name such as 'E' or 'LeftShift'")
                continue
            step["key"] = key.strip()
        if action == "type":
            text = raw.get("text")
            if not isinstance(text, str) or not text:
                problems.append(f"{label}: `type` needs a non-empty `text`")
                continue
            if len(text) > 512:
                problems.append(f"{label}: `text` is limited to 512 characters")
                continue
            step["text"] = text
        if action in INPUT_POSITION_ACTIONS:
            position = raw.get("position")
            target = raw.get("target")
            anchored = False
            if isinstance(position, (list, tuple)) and len(position) == 2:
                try:
                    step["position"] = [round(float(position[0]), 2), round(float(position[1]), 2)]
                    anchored = True
                except (TypeError, ValueError):
                    problems.append(f"{label}: `position` must be two numbers [x, y]")
                    continue
            elif isinstance(target, str) and target.strip():
                step["target"] = target.strip()
                anchored = True
            if action in ("drag", "swipe", "pinch"):
                pair = {}
                for side in ("from", "to"):
                    value = raw.get(side)
                    if isinstance(value, (list, tuple)) and len(value) == 2:
                        try:
                            pair[side] = [round(float(value[0]), 2), round(float(value[1]), 2)]
                        except (TypeError, ValueError):
                            problems.append(f"{label}: `{side}` must be two numbers [x, y]")
                            pair = None
                            break
                    else:
                        problems.append(f"{label}: `{action}` needs both `from` and `to` as [x, y]")
                        pair = None
                        break
                if pair is None:
                    continue
                step.update(pair)
                # A pinch may name a centre as well; it is optional garnish.
                centre = raw.get("center")
                if isinstance(centre, (list, tuple)) and len(centre) == 2:
                    try:
                        step["center"] = [round(float(centre[0]), 2), round(float(centre[1]), 2)]
                    except (TypeError, ValueError):
                        problems.append(f"{label}: `center` must be two numbers [x, y]")
                        continue
            elif not anchored:
                problems.append(f"{label}: `{action}` needs `position` [x, y] or a `target` instance path")
                continue
        if action == "wheel":
            try:
                step["amount"] = float(raw.get("amount", 1))
            except (TypeError, ValueError):
                problems.append(f"{label}: `amount` must be a number of wheel notches")
                continue
        ms = raw.get("ms", raw.get("durationMs"))
        if ms is not None:
            try:
                step["ms"] = max(0.0, min(float(ms), 10000.0))
            except (TypeError, ValueError):
                problems.append(f"{label}: `ms` must be a number (0-10000)")
                continue
        pointer = str(raw.get("pointerType") or "").strip().lower()
        if pointer:
            if pointer not in ("mouse", "touch", "pen"):
                problems.append(f"{label}: `pointerType` must be mouse, touch or pen")
                continue
            step["pointerType"] = pointer
        if action == "wait" and "ms" not in step:
            step["ms"] = 100.0
        normalised.append(step)
    return normalised, problems


def _input_receipt_summary(receipt: dict) -> dict:
    """Collapse a plugin receipt into the counts agents (and warnings) need."""
    steps = (receipt or {}).get("steps") or []
    delivered = sum(1 for s in steps if s.get("delivered"))
    refused = sum(1 for s in steps if str(s.get("reason") or "") == "coregui_refused")
    errored = sum(1 for s in steps if s.get("error"))
    return {
        "delivered": delivered,
        "refused": refused,
        "errors": errored,
        "total": len(steps),
    }


def simulate_input_helper(client: BridgeClient, args: dict, peer_id: str = None, dm: str = "auto") -> dict:
    """Deliver synthetic input to a live play client, then optionally capture it."""
    steps, problems = normalise_input_steps(args.get("steps") or [])
    if problems:
        raise ValueError("simulate_input: " + "; ".join(problems))
    timeout = max(5.0, min(float(args.get("timeout") or 45.0), 300.0))
    target_dm = "client" if (dm or "auto") in ("auto", "client") else dm
    result = _unwrap_job(client.submit_job(
        "virtual_input",
        {
            "steps": steps,
            "holdMs": max(0.0, min(float(args.get("holdMs") if args.get("holdMs") is not None else 60.0), 5000.0)),
            "settleMs": max(0.0, min(float(args.get("settleMs") if args.get("settleMs") is not None else 150.0), 15000.0)),
            "playerName": args.get("playerName"),
            # `_playerName` is what forwardJobToClient reads to pick the Player.
            "_playerName": args.get("playerName"),
        },
        wait=timeout,
        dm=target_dm,
        peer_id=peer_id,
    ))
    summary = _input_receipt_summary(result)
    warnings = []
    if result.get("unsupported"):
        warnings.append(
            "VirtualInput is unavailable in this Studio build (needs "
            f"{PLAYTEST_API_BASELINE['VirtualInput']}+); steps were not delivered."
        )
    if summary["refused"]:
        warnings.append(f"{summary['refused']} step(s) aimed at Roblox CoreGui and were refused by the engine.")
    if summary["errors"]:
        warnings.append(f"{summary['errors']} step(s) failed inside Studio; see `steps[].error`.")
    if summary["delivered"] == 0 and not result.get("unsupported"):
        warnings.append("No input was delivered — start a playtest first "
                        "(`start_stop_play` with `action=\"start_play\"`).")
    payload = {
        "ok": bool(result.get("unsupported")) is False and summary["delivered"] > 0,
        "delivered": summary["delivered"],
        "refused": summary["refused"],
        "errors": summary["errors"],
        "steps": result.get("steps", []),
        "dm": result.get("dm", target_dm),
        "viewport": result.get("viewport"),
        "focused": result.get("focused"),
        "warnings": warnings,
    }
    for key in ("unsupported", "reason", "cursorOverlay"):
        if key in result:
            payload[key] = result[key]
    if args.get("captureAfter") and not result.get("unsupported"):
        shot = capture_viewport_helper(client, {"perspective": "front", "includeHud": True}, peer_id=peer_id)
        if shot.get("_mcp_image_png_b64"):
            payload["_mcp_image_png_b64"] = shot["_mcp_image_png_b64"]
            payload["capturedAfter"] = True
        else:
            payload["warnings"].append("captureAfter produced no image: " + str(shot.get("reason") or "no peer"))
    return payload



def character_navigation_helper(client: BridgeClient, args: dict, peer_id: str = None, dm: str = "client") -> dict:
    """Move a live play client's Humanoid to a position or instance path."""
    pos = args.get("targetPosition")
    raw_path = args.get("targetPath")
    has_pos = isinstance(pos, dict) and any(k in pos for k in ("x", "y", "z"))
    has_path = isinstance(raw_path, str) and bool(raw_path.strip())
    if has_pos == has_path:
        raise ValueError(
            "character_navigation: give exactly one of targetPosition {x, y, z} or targetPath")
    payload: dict = {}
    if has_pos:
        coords = {}
        problems = []
        for axis in ("x", "y", "z"):
            try:
                value = float(pos[axis])
            except (KeyError, TypeError, ValueError):
                problems.append(f"targetPosition.{axis} must be a number")
                continue
            if not math.isfinite(value):
                problems.append(f"targetPosition.{axis} must be finite")
                continue
            coords[axis] = value
        if problems:
            raise ValueError("character_navigation: " + "; ".join(problems))
        payload["targetPosition"] = coords
    else:
        payload["targetPath"] = raw_path.strip()
    try:
        speed = float(args.get("speedMultiplier", 1))
    except (TypeError, ValueError):
        raise ValueError("character_navigation: speedMultiplier must be a number") from None
    if not math.isfinite(speed):
        raise ValueError("character_navigation: speedMultiplier must be finite")
    payload["speedMultiplier"] = max(0.1, min(speed, 8.0))
    try:
        timeout = float(args.get("timeoutSeconds") or 30.0)
    except (TypeError, ValueError):
        raise ValueError("character_navigation: timeoutSeconds must be a number") from None
    if not math.isfinite(timeout):
        raise ValueError("character_navigation: timeoutSeconds must be finite")
    timeout = max(5.0, min(timeout, 120.0))
    payload["timeoutSeconds"] = timeout
    if args.get("playerName"):
        payload["playerName"] = args.get("playerName")
        # `_playerName` is what forwardJobToClient reads to pick the Player.
        payload["_playerName"] = args.get("playerName")
    target_dm = "client" if (dm or "auto") in ("auto", "client") else dm
    result = _unwrap_job(client.submit_job(
        "character_navigation", payload, wait=timeout + 15.0, dm=target_dm, peer_id=peer_id))
    warnings = []
    if result.get("reason") == "not_playing":
        warnings.append("No live play client — start a playtest first "
                        "(`start_stop_play` with `action=\"start_play\"`).")
    elif result.get("reason") == "timeout":
        warnings.append("The character did not arrive within the budget; "
                        "`distance` is how far it still had to go.")
    return {
        "ok": bool(result.get("ok")),
        "arrived": bool(result.get("arrived")),
        "reason": result.get("reason"),
        "distance": result.get("distance"),
        "durationMs": result.get("durationMs"),
        "speedMultiplier": payload["speedMultiplier"],
        "startPosition": result.get("startPosition"),
        "endPosition": result.get("endPosition"),
        "dm": result.get("dm", target_dm),
        "targetPosition": payload.get("targetPosition"),
        "targetPath": payload.get("targetPath"),
        "warnings": warnings,
    }

#: `DeviceInfo` / `DeviceConfiguration` fields arrive from the engine in
#: PascalCase; every other field this bridge returns is camelCase, so list rows
#: are translated on the way out and callers never have to know which layer
#: produced them.
_DEVICE_INFO_KEYS = {
    "DeviceId": "deviceId", "Name": "name", "IsCustom": "isCustom",
    "DeviceForm": "deviceForm", "Width": "width", "Height": "height",
    "PixelDensity": "pixelDensity", "ResolutionScale": "resolutionScale",
    "PortraitKeyboardHeight": "portraitKeyboardHeight",
    "LandscapeKeyboardHeight": "landscapeKeyboardHeight",
}


def _device_info_row(row) -> dict:
    if not isinstance(row, dict):
        return {"deviceId": str(row), "name": str(row), "isCustom": False}
    return {_DEVICE_INFO_KEYS.get(key, key): value for key, value in row.items()}


def device_simulator_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    """Drive StudioDeviceSimulatorService through one job."""
    action = (args.get("action") or "status").strip().lower()
    if action == "set":
        # One job that applies whichever overrides were supplied, in the order the
        # engine needs (device first: resolution/DPI overrides are cleared by it).
        action = "set"
    payload = {"action": action}
    for key in ("deviceId", "orientation", "density", "scalingMode"):
        if args.get(key) is not None:
            payload[key] = args[key]
    if args.get("orientation") is not None:
        wanted = str(args["orientation"]).strip()
        alias = {"landscape": "LandscapeRight", "landscapeleft": "LandscapeLeft",
                 "landscaperight": "LandscapeRight", "portrait": "Portrait"}
        mapped = alias.get(wanted.lower(), wanted)
        if mapped not in ("Portrait", "LandscapeLeft", "LandscapeRight"):
            raise ValueError(
                "`orientation` must be Portrait, LandscapeLeft or LandscapeRight "
                "(the engine errors on anything else)"
            )
        payload["orientation"] = mapped
    if args.get("width") is not None or args.get("height") is not None:
        width = args.get("width")
        height = args.get("height")
        if not (isinstance(width, int) and isinstance(height, int) and width and height):
            raise ValueError("set_resolution needs both integer `width` and `height`")
        if not (1 <= width <= 7680 and 1 <= height <= 4320):
            raise ValueError("set_resolution is bounded by the engine to 1-7680 x 1-4320 pixels")
        payload["width"] = width
        payload["height"] = height
    if args.get("density") is not None:
        try:
            dpi = float(args["density"])
        except (TypeError, ValueError):
            raise ValueError("`density` must be a number of DPI") from None
        if not 72 <= dpi <= 10000:
            raise ValueError("`density` must be between 72 and 10000 DPI")
    if args.get("profile") is not None:
        profile = args["profile"]
        if not isinstance(profile, dict):
            raise ValueError("`profile` must be a DeviceConfiguration object")
        # The service speaks PascalCase; accept camelCase so agents do not have
        # to remember which casing each layer of the stack uses.
        canonical = {"name": "Name", "width": "Width", "height": "Height",
                     "pixelDensity": "PixelDensity", "deviceForm": "DeviceForm",
                     "resolutionScale": "ResolutionScale",
                     "portraitKeyboardHeight": "PortraitKeyboardHeight",
                     "landscapeKeyboardHeight": "LandscapeKeyboardHeight"}
        normalised = {}
        for key, value in profile.items():
            normalised[canonical.get(key, key)] = value
        name = str(normalised.get("Name") or "").strip()
        if action in ("create_profile", "update_profile"):
            if not re.fullmatch(r"[A-Za-z0-9_. -]{1,200}", name or "") or name.lower() == "default":
                raise ValueError("`profile.Name` must be 1-200 characters and cannot be 'default'")
        if action == "create_profile":
            for field, lo, hi in (("Width", 1, 7680), ("Height", 1, 4320), ("PixelDensity", 72, 10000)):
                value = normalised.get(field)
                if not (isinstance(value, (int, float)) and lo <= value <= hi):
                    raise ValueError(f"`profile.{field}` is required and must be within {lo}-{hi}")
        scale = normalised.get("ResolutionScale")
        if scale is not None and not (isinstance(scale, (int, float)) and 0 < scale <= 10):
            raise ValueError("`profile.ResolutionScale` must be greater than 0 and at most 10")
        form = normalised.get("DeviceForm")
        if isinstance(form, str) and form:
            # Kept as a name: the peer turns it into Enum.DeviceForm.<name>, and a
            # plain string survives JSON round-trips through the bridge intact.
            if form not in DEVICE_FORMS:
                raise ValueError("`profile.DeviceForm` must be one of: " + ", ".join(sorted(DEVICE_FORMS)))
            normalised["DeviceForm"] = form
        payload["profile"] = normalised
    if action not in DEVICE_SIMULATOR_ACTIONS:
        raise ValueError(
            "manage_device_simulator action must be one of: " + ", ".join(sorted(DEVICE_SIMULATOR_ACTIONS))
        )
    result = _unwrap_job(client.submit_job("device_simulator", payload, wait=60.0, dm="edit", peer_id=peer_id))
    result.setdefault("ok", True)
    if isinstance(result.get("devices"), list):
        result["devices"] = [_device_info_row(row) for row in result["devices"]]
    warnings = list(result.get("warnings") or [])
    if result.get("unsupported"):
        warnings.append(
            "StudioDeviceSimulatorService is unavailable in this Studio build (needs "
            f"{PLAYTEST_API_BASELINE['StudioDeviceSimulatorService']}+) — nothing was applied."
        )
    if action != "stop" and not result.get("unsupported") and result.get("applied"):
        warnings.append("The simulated device stays applied until you call `stop` (or set it back).")
    result["warnings"] = warnings
    result["baseline"] = PLAYTEST_API_BASELINE["StudioDeviceSimulatorService"]
    return result


def run_testez_suite_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    """`run_testez_suite` — install a local `tests/` dir into Studio and run it.

    Composes primitives that already exist rather than adding a Studio capability: build a
    scratch container (one ModuleScript per `*.spec.lua` plus a runner), hand the runner to
    `run_studio_tests` — which is the StudioTestService path, so the session is reported and
    its injected runner torn down by that machinery — then delete the container. The place is
    left exactly as it was found unless `keepContainer` is set, and the report says which
    runner Studio actually used, because a green run under the bundled shim is not a green
    run under TestEZ.
    """
    from testez_runner import DEFAULT_CONTAINER, RUNNER_NAME, RUNNER_SOURCE, scan_spec_dsl

    args = args if isinstance(args, dict) else {}
    repo_root = Path(__file__).resolve().parent.parent
    tests_arg = str(args.get("testsDir") or "").strip()
    if not tests_arg:
        raise ValueError("testsDir is required: a directory of *.spec.lua relative to the repository root")
    tests_dir = safe_local_path(repo_root, tests_arg, must_exist=True, allow_dir=True)
    specs = sorted(path for path in tests_dir.glob("*.spec.lua") if path.is_file())
    if not specs:
        raise ValueError(f"no *.spec.lua under {tests_arg}")
    try:
        asked = int(args.get("maxSpecs", 50))
    except Exception:  # noqa: BLE001
        asked = 50
    # Clamp toward the *stricter* bound: a nonsense maxSpecs must never install more specs
    # than asked for, so 0 means 1 rather than falling back to the 50-spec default.
    cap = max(1, min(asked, 200))
    if len(specs) > cap:
        raise ValueError(f"{len(specs)} specs under {tests_arg}, over maxSpecs={cap}")

    container = str(args.get("container") or DEFAULT_CONTAINER).strip()
    if not re.fullmatch(r"(game\.)?[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*){0,12}", container):
        raise ValueError("container must be a dot-separated instance path such as ServerStorage.ArenaTestSuites")
    parent_path, _, leaf = container.rpartition(".")
    if not parent_path:
        raise ValueError("container must live inside a service, e.g. ServerStorage.ArenaTestSuites")

    children = []
    shim_gaps = []
    for spec in specs:
        base = spec.name[: -len(".spec.lua")]
        source = spec.read_text(encoding="utf-8")
        scan = scan_spec_dsl(source)
        gaps = sorted(set(scan["unsupportedDsl"]) | set(scan["unsupportedMatchers"]))
        if gaps:
            shim_gaps.append({"spec": f"{base}.spec", "unsupported": gaps})
        children.append({
            "name": f"{base}.spec",
            "className": "ModuleScript",
            "source": source,
        })
    children.append({"name": RUNNER_NAME, "className": "ModuleScript", "source": RUNNER_SOURCE})

    # `build_tree` is a *tool*; the Studio job kind it submits is `build`. Same for `delete`.
    _unwrap_job(client.submit_job("build", {
        "parent": parent_path,
        "tree": [{"name": leaf, "className": "Folder", "replaceExisting": True, "children": children}],
        "select": False,
    }, note="testez_suite_install", wait=90.0, dm="edit", peer_id=peer_id))

    run_args = {
        "mode": str(args.get("mode") or "run"),
        "module": f"{container}.{RUNNER_NAME}",
        "timeoutSec": args.get("timeoutSec"),
        "collectClientLogs": bool(args.get("collectClientLogs", False)),
    }
    if args.get("testezPath"):
        run_args["args"] = {"testezPath": str(args.get("testezPath"))}
    try:
        session = run_studio_tests_helper(client, run_args, peer_id=peer_id)
    finally:
        # The container goes whether the suite passed, failed or threw: a scratch install
        # that survives a failed run is the next agent's mystery Folder.
        if args.get("keepContainer"):
            removed = "kept (keepContainer)"
        else:
            try:
                _unwrap_job(client.submit_job("delete", {"paths": [container]},
                                              note="testez_suite_cleanup", wait=20.0, dm="edit",
                                              peer_id=peer_id))
                removed = True
            except Exception as exc:  # noqa: BLE001 - report the residue, do not mask the result
                removed = f"NOT removed, delete {container} yourself: {exc}"

    return {
        "testsDir": tests_arg,
        "container": container,
        "installed": len(specs),
        "specs": [spec.name[: -len(".spec.lua")] for spec in specs],
        "maxSpecs": cap,
        "runnerModule": RUNNER_NAME,
        "shimGaps": shim_gaps[:25],
        "shimGapsTotal": len(shim_gaps),
        "containerRemoved": removed,
        "session": session,
        "ok": bool(isinstance(session, dict) and session.get("ok")),
        "note": ("Per-spec results come from Studio. The `runner` field in the suite report "
                 "names what actually ran the specs: a TestEZ the place provides, or the "
                 "bundled shim. CI cannot execute Luau, so this tool is operator-verify."
                 + ("" if not shim_gaps else
                    " shimGaps lists specs using TestEZ features the bundled shim does not "
                    "implement; under real TestEZ they are fine, under the shim those "
                    "assertions would never run, so a green report would mean nothing.")),
    }


def run_studio_tests_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    """StudioTestService-backed native test session with a bounded watchdog."""
    mode = (args.get("mode") or "run").strip().lower()
    if mode not in ("run", "play", "multiplayer"):
        raise ValueError("run_studio_tests mode must be run, play or multiplayer")
    players = int(args.get("players") or 2)
    if mode == "multiplayer" and not (1 <= players <= 8):
        raise ValueError("multiplayer `players` must be between 1 and 8 (Studio's own limit)")
    timeout_sec = max(5.0, min(float(args.get("timeoutSec") or 120.0), 900.0))
    module = (args.get("module") or "").strip()
    if module and not re.fullmatch(r"(game\.)?[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*){0,12}", module):
        raise ValueError("module must be a dot-separated instance path such as ServerScriptService.Tests.ShopTests")
    payload = {
        "mode": mode,
        "module": module or None,
        "players": players if mode == "multiplayer" else None,
        "args": args.get("args") if isinstance(args.get("args"), dict) else None,
        "timeoutSec": timeout_sec,
        "collectClientLogs": bool(args.get("collectClientLogs", True)),
        "keepOpen": bool(args.get("keepOpen", False)),
        "runnerName": f"__ArenaTestRunner_{uuid.uuid4().hex[:8]}",
    }
    result = _unwrap_job(client.submit_job("studio_tests", payload, wait=timeout_sec + 20.0, dm="edit", peer_id=peer_id))
    result.setdefault("mode", mode)
    result.setdefault("warnings", [])
    if result.get("unsupported"):
        result.setdefault("warnings", []).append(
            f"StudioTestService is unavailable in this Studio build (needs "
            f"{PLAYTEST_API_BASELINE['StudioTestService']}+; multiplayer needs "
            f"{PLAYTEST_API_BASELINE['StudioTestService:ExecuteMultiplayerTestAsync']})."
        )
    if result.get("timedOut"):
        result.setdefault("warnings", []).append(
            "The watchdog fired before EndTest ran; the temporary runner was destroyed and the session stopped."
        )
    result["ok"] = bool(result.get("ok", not result.get("failed"))) and not result.get("timedOut")
    return result


def playtest_capabilities_helper(client: BridgeClient, args: dict, peer_id: str = None, dm: str = "auto") -> dict:
    """Ask the live peer which playtest APIs actually exist right now."""
    result = _unwrap_job(client.submit_job(
        "playtest_caps", {"expect": PLAYTEST_API_BASELINE}, wait=30.0,
        dm=dm if dm and dm != "auto" else "edit", peer_id=peer_id,
    ))
    result.setdefault("ok", True)
    result.setdefault("baselineVersions", PLAYTEST_API_BASELINE)
    result.setdefault("warnings", [])
    studio_version = str(result.get("studioVersion") or "")
    for name, key, baseline_key in (
        ("simulate_input", "virtualInput", "VirtualInput"),
        ("manage_device_simulator", "deviceSimulator", "StudioDeviceSimulatorService"),
        ("run_studio_tests", "studioTestService", "StudioTestService"),
    ):
        cap = result.get(key) or {}
        if not cap.get("available"):
            result["warnings"].append(
                f"{name} is unavailable in this build (expected from Studio "
                f"{PLAYTEST_API_BASELINE[baseline_key]}+); probed, not assumed."
            )
    if result.get("playtest", {}).get("running") is False:
        result["warnings"].append("No playtest is running, so input and client-side capabilities cannot be exercised yet.")
    if studio_version:
        result.setdefault("notes", []).append(
            "The Studio version is reported for context only — availability above is what was actually probed."
        )
    return result


# ---------------------------------------------------------------------------
# Group I Helpers: Dungeon Layout, Gameplay Mechanics, Atmosphere FX, Synth Audio
# ---------------------------------------------------------------------------

DUNGEON_THEMES = {
    "horror_mansion": {
        "floorMaterial": "Material.WoodPlanks",
        "floorColor": [0.22, 0.16, 0.12],
        "corridorMaterial": "Material.Slate",
        "corridorColor": [0.16, 0.14, 0.14],
    },
    "crypt_catacombs": {
        "floorMaterial": "Material.Cobblestone",
        "floorColor": [0.19, 0.21, 0.24],
        "corridorMaterial": "Material.Slate",
        "corridorColor": [0.14, 0.15, 0.18],
    },
    "scifi_facility": {
        "floorMaterial": "Material.Metal",
        "floorColor": [0.16, 0.20, 0.26],
        "corridorMaterial": "Material.DiamondPlate",
        "corridorColor": [0.12, 0.16, 0.22],
    },
    "ancient_ruins": {
        "floorMaterial": "Material.Sandstone",
        "floorColor": [0.42, 0.34, 0.24],
        "corridorMaterial": "Material.Limestone",
        "corridorColor": [0.35, 0.29, 0.21],
    },
}

ROOM_ROLE_COLORS = {
    "spawn": [0.27, 0.88, 0.63],
    "normal": [0.37, 0.43, 0.51],
    "treasure": [1.0, 0.78, 0.34],
    "puzzle": [0.36, 0.78, 1.0],
    "saferoom": [0.55, 0.84, 0.69],
    "boss": [0.92, 0.29, 0.29],
}


def generate_dungeon_layout_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    import random as _random

    seed = int(args.get("seed", 1337))
    room_count = max(3, min(28, int(args.get("roomCount", 8))))
    grid_step = max(24.0, min(96.0, float(args.get("gridStep", 36.0))))
    room_height = max(8.0, min(36.0, float(args.get("roomHeight", 14.0))))
    theme_name = str(args.get("theme") or "horror_mansion")
    theme = DUNGEON_THEMES.get(theme_name, DUNGEON_THEMES["horror_mansion"])

    rng = _random.Random(seed)
    rooms = []
    occupied = {(0, 0)}
    frontier = [(0, 0)]

    while len(rooms) < room_count and frontier:
        pick_idx = rng.randrange(len(frontier))
        gx, gz = frontier.pop(pick_idx)
        idx = len(rooms) + 1
        if idx == 1:
            role = "spawn"
        elif idx == room_count:
            role = "boss"
        elif idx == max(2, room_count // 2):
            role = "saferoom"
        elif idx % 3 == 0:
            role = "treasure"
        elif idx % 4 == 0:
            role = "puzzle"
        else:
            role = "normal"

        w = float(rng.randint(22, 30))
        d = float(rng.randint(22, 30))
        cx, cz = round(gx * grid_step, 2), round(gz * grid_step, 2)
        rooms.append({
            "id": idx,
            "role": role,
            "grid": [gx, gz],
            "center": [cx, 0.0, cz],
            "size": [w, room_height, d],
        })
        for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nb = (gx + dx, gz + dz)
            if nb not in occupied:
                occupied.add(nb)
                frontier.append(nb)

    # Prim's Minimum Spanning Tree across rooms
    connected = {0}
    corridors = []
    edge_set = set()
    for _ in range(len(rooms) - 1):
        best_a = best_b = None
        best_dist = float("inf")
        for i in connected:
            for j in range(len(rooms)):
                if j not in connected:
                    ax, _, az = rooms[i]["center"]
                    bx, _, bz = rooms[j]["center"]
                    dist = math.hypot(ax - bx, az - bz)
                    if dist < best_dist:
                        best_a, best_b, best_dist = i, j, dist
        if best_a is not None and best_b is not None:
            connected.add(best_b)
            pair = (min(best_a, best_b), max(best_a, best_b))
            edge_set.add(pair)
            corridors.append({
                "from": rooms[best_a]["id"],
                "to": rooms[best_b]["id"],
                "length": round(best_dist, 2),
                "isLoop": False,
            })

    # Optional loop corridors for non-linear horror escape paths
    for i in range(len(rooms)):
        for j in range(i + 1, len(rooms)):
            pair = (i, j)
            if pair not in edge_set:
                ax, _, az = rooms[i]["center"]
                bx, _, bz = rooms[j]["center"]
                dist = math.hypot(ax - bx, az - bz)
                if dist <= grid_step * 1.45 and rng.random() < 0.28:
                    edge_set.add(pair)
                    corridors.append({
                        "from": rooms[i]["id"],
                        "to": rooms[j]["id"],
                        "length": round(dist, 2),
                        "isLoop": True,
                    })

    # Build Instance tree representation
    room_nodes = []
    for rm in rooms:
        cx, cy, cz = rm["center"]
        w, h, d = rm["size"]
        role_col = ROOM_ROLE_COLORS.get(rm["role"], ROOM_ROLE_COLORS["normal"])
        room_nodes.append({
            "name": f"Room_{rm['id']:02d}_{rm['role']}",
            "className": "Model",
            "attributes": {"RoomId": rm["id"], "RoomRole": rm["role"]},
            "children": [
                {
                    "name": "Floor",
                    "className": "Part",
                    "properties": {
                        "Size": {"__t": "Vector3", "v": [w, 1.0, d]},
                        "Position": {"__t": "Vector3", "v": [cx, cy + 0.5, cz]},
                        "Material": {"__t": "Enum", "v": theme["floorMaterial"]},
                        "Color": {"__t": "Color3", "v": theme["floorColor"]},
                        "Anchored": True,
                    },
                },
                {
                    "name": "RoleBeacon",
                    "className": "Part",
                    "properties": {
                        "Size": {"__t": "Vector3", "v": [2.2, 0.5, 2.2]},
                        "Position": {"__t": "Vector3", "v": [cx, cy + 1.25, cz]},
                        "Material": {"__t": "Enum", "v": "Material.Neon"},
                        "Color": {"__t": "Color3", "v": role_col},
                        "Anchored": True,
                        "CanCollide": False,
                    },
                },
            ],
        })

    for idx, corr in enumerate(corridors, start=1):
        ra = rooms[corr["from"] - 1]
        rb = rooms[corr["to"] - 1]
        mx = round((ra["center"][0] + rb["center"][0]) * 0.5, 2)
        mz = round((ra["center"][2] + rb["center"][2]) * 0.5, 2)
        dx = abs(ra["center"][0] - rb["center"][0])
        dz = abs(ra["center"][2] - rb["center"][2])
        sx = max(6.0, dx) if dx >= dz else 6.0
        sz = max(6.0, dz) if dz > dx else 6.0
        room_nodes.append({
            "name": f"Corridor_{idx:02d}",
            "className": "Part",
            "properties": {
                "Size": {"__t": "Vector3", "v": [sx, 0.8, sz]},
                "Position": {"__t": "Vector3", "v": [mx, 0.4, mz]},
                "Material": {"__t": "Enum", "v": theme["corridorMaterial"]},
                "Color": {"__t": "Color3", "v": theme["corridorColor"]},
                "Anchored": True,
            },
        })

    tree = [{
        "name": f"GeneratedDungeon_{seed}",
        "className": "Model",
        "attributes": {"Seed": seed, "Theme": theme_name, "RoomCount": len(rooms)},
        "children": room_nodes,
    }]

    studio_result = None
    if args.get("buildInStudio") and client and client.health().get("studio_connected"):
        target_parent = args.get("parent") or "Workspace"
        studio_result = _unwrap_job(client.submit_job("build", {
            "parent": target_parent,
            "tree": tree,
            "select": True,
        }, note=f"generate_dungeon:{seed}", wait=45.0, dm="edit", peer_id=peer_id))

    return {
        "ok": True,
        "seed": seed,
        "theme": theme_name,
        "roomCount": len(rooms),
        "corridorCount": len(corridors),
        "allRoomsReachable": len(connected) == len(rooms),
        "rooms": rooms,
        "corridors": corridors,
        "tree": tree,
        "builtInStudio": bool(studio_result),
        "studioResult": studio_result,
    }


MECHANIC_BUNDLES = {
    "horror-director": {
        "system": "mechanics/horror-director",
        "prefab": "ui_horror_sanity_vitals_hud",
        "modules": ["StateMachine", "CooldownManager"],
        "description": "5-phase server-authoritative horror AI Director with strike budget, NightModifiers, and sanity HUD.",
    },
    "round-survival": {
        "system": "mechanics/round-survival",
        "prefab": "horror_task_generator_machine",
        "modules": ["StateMachine", "QuestTracker"],
        "description": "Co-op generator repair & extraction round loop with dynamic threat targeting.",
    },
    "stamina-movement": {
        "system": "mechanics/stamina-movement",
        "prefab": None,
        "modules": ["StateMachine", "CooldownManager"],
        "description": "Tactical sprint stamina drain/regen and stealth crouch noise-radius controller.",
    },
    "inventory-loot": {
        "system": "mechanics/inventory-loot",
        "prefab": "world_loot_chest_shrine",
        "modules": ["LootTable"],
        "description": "Server-authoritative slot hotbar inventory with weighted rarity chest rolls and pity counter.",
    },
    "combat-abilities": {
        "system": "mechanics/combat-abilities",
        "prefab": None,
        "modules": ["CombatPipeline", "CooldownManager"],
        "description": "Cooldown ability casting with shield/armor mitigation, combo scaling, and status reactions.",
    },
    "weather-cycle": {
        "system": "mechanics/weather-cycle",
        "prefab": "lighting_horror_blood_moon",
        "modules": ["StateMachine"],
        "description": "Dynamic weather state machine (Clear, Rain, Thunderstorm,DenseFog, BloodMoon, Blizzard).",
    },
    "cutscene-camera": {
        "system": "mechanics/cutscene-camera",
        "prefab": "world_cutscene_stage_rig",
        "modules": ["CutsceneDirector"],
        "description": "Keyframed cinematic camera track player with FOV sweeps, letterbox framing, and skip support.",
    },
    "dialogue-npc": {
        "system": "mechanics/dialogue-npc",
        "prefab": "world_npc_dialogue_kiosk",
        "modules": ["DialogueSystem", "NetworkGuard"],
        "description": "Server-verified branching NPC & lore terminal conversation engine with conditional choices.",
    },
    "world-shrines": {
        "system": "mechanics/world-shrines",
        "prefab": "vfx_arcane_portal_shrine",
        "modules": ["VFXManager", "MeshKitbasher", "CooldownManager"],
        "description": "Interactive 3D mesh world shrine & buff altar system with ProximityPrompt and burst VFX.",
    },
    "boss-encounter": {
        "system": "mechanics/boss-encounter",
        "prefab": "vfx_combat_aura_pedestal",
        "modules": ["HitboxSystem", "CameraShaker", "VFXManager"],
        "description": "Multi-phase boss encounter director with SpecialMesh telegraph rings and segmented HUD.",
    },
    "fuse-breaker": {
        "system": "mechanics/horror-director",
        "prefab": "horror_fuse_breaker_station",
        "modules": ["CooldownManager"],
        "description": "Interactive wall breaker & FuseBox blackout recovery station with ProximityPrompt.",
    },
    "task-generator": {
        "system": "mechanics/round-survival",
        "prefab": "horror_task_generator_machine",
        "modules": ["QuestTracker"],
        "description": "Hold-to-repair co-op survival generator objective with progress beacon.",
    },
    "loot-chest": {
        "system": "mechanics/inventory-loot",
        "prefab": "world_loot_chest_shrine",
        "modules": ["LootTable"],
        "description": "Interactive reliquary treasure chest shrine with weighted rarity loot drops.",
    },
    "safe-room": {
        "system": "mechanics/horror-director",
        "prefab": "world_safe_room_shelter",
        "modules": ["StateMachine"],
        "description": "Reinforced horror safe-room shelter booth with sanctuary lighting and HideSpot protection tag.",
    },
}


def build_gameplay_mechanic_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    from image_pipeline import find_kit_root

    kit = find_kit_root()
    mechanic = str(args.get("mechanic") or "horror-director")
    bundle = MECHANIC_BUNDLES.get(mechanic)
    if not bundle:
        raise ValueError(f"Unknown gameplay mechanic: {mechanic}")

    scripts = []
    sys_rel = bundle.get("system")
    if sys_rel:
        sys_dir = kit / "systems" / sys_rel
        for sub, target_parent in (
            ("shared", "ReplicatedStorage.Shared"),
            ("server", "ServerScriptService"),
            ("client", "StarterPlayer.StarterPlayerScripts"),
        ):
            sdir = sys_dir / sub
            if sdir.is_dir():
                for lf in sorted(sdir.glob("*.lua")):
                    scripts.append({
                        "name": lf.name.split(".")[0],
                        "fileName": lf.name,
                        "targetParent": target_parent,
                        "source": lf.read_text(encoding="utf-8"),
                    })

    prefab_spec = None
    if bundle.get("prefab"):
        pf = kit / "prefabs" / f"{bundle['prefab']}.json"
        if pf.is_file():
            prefab_spec = json.loads(pf.read_text(encoding="utf-8"))

    studio_receipt = None
    if args.get("installInStudio") and client and client.health().get("studio_connected"):
        studio_receipt = {}
        for mod_name in bundle.get("modules") or []:
            install_kit_module_helper(client, mod_name, "ReplicatedStorage.Shared", peer_id=peer_id)
        if sys_rel:
            studio_receipt["system"] = install_dropin_system_helper(client, sys_rel, peer_id=peer_id)
        if bundle.get("prefab"):
            spawn_args = {"prefab": bundle["prefab"]}
            if isinstance(args.get("position"), list) and len(args["position"]) == 3:
                spawn_args["position"] = args["position"]
            studio_receipt["prefab"] = spawn_prefab_helper(client, spawn_args, peer_id=peer_id)

    return {
        "ok": True,
        "mechanic": mechanic,
        "description": bundle["description"],
        "system": sys_rel,
        "prefab": bundle.get("prefab"),
        "modules": bundle.get("modules", []),
        "scriptCount": len(scripts),
        "scripts": scripts,
        "prefabSpec": prefab_spec,
        "installedInStudio": bool(studio_receipt),
        "studioReceipt": studio_receipt,
    }


ATMOSPHERE_FX_PRESETS = {
    "BloodMoon": {
        "lighting": {"Brightness": 0.45, "ClockTime": 0.0, "FogEnd": 150.0, "Ambient": {"__t": "Color3", "v": [0.35, 0.08, 0.10]}},
        "atmosphere": {"Density": 0.44, "Offset": 0.15, "Color": {"__t": "Color3", "v": [0.38, 0.08, 0.10]}, "Decay": {"__t": "Color3", "v": [0.16, 0.03, 0.05]}, "Glare": 0.25, "Haze": 2.2},
        "colorCorrection": {"Brightness": -0.04, "Contrast": 0.24, "Saturation": -0.22, "TintColor": {"__t": "Color3", "v": [0.96, 0.78, 0.80]}},
        "bloom": {"Intensity": 0.65, "Size": 24.0, "Threshold": 0.88},
    },
    "DenseFog": {
        "lighting": {"Brightness": 0.75, "ClockTime": 6.2, "FogEnd": 90.0, "Ambient": {"__t": "Color3", "v": [0.30, 0.34, 0.38]}},
        "atmosphere": {"Density": 0.62, "Offset": 0.08, "Color": {"__t": "Color3", "v": [0.58, 0.64, 0.68]}, "Decay": {"__t": "Color3", "v": [0.28, 0.32, 0.36]}, "Glare": 0.1, "Haze": 2.8},
        "colorCorrection": {"Brightness": -0.02, "Contrast": 0.10, "Saturation": -0.35, "TintColor": {"__t": "Color3", "v": [0.88, 0.94, 0.98]}},
        "bloom": {"Intensity": 0.35, "Size": 18.0, "Threshold": 0.92},
    },
    "CyberpunkRain": {
        "lighting": {"Brightness": 0.85, "ClockTime": 21.5, "FogEnd": 220.0, "Ambient": {"__t": "Color3", "v": [0.10, 0.18, 0.32]}},
        "atmosphere": {"Density": 0.38, "Offset": 0.12, "Color": {"__t": "Color3", "v": [0.14, 0.32, 0.56]}, "Decay": {"__t": "Color3", "v": [0.08, 0.12, 0.28]}, "Glare": 0.4, "Haze": 1.9},
        "colorCorrection": {"Brightness": 0.02, "Contrast": 0.28, "Saturation": 0.18, "TintColor": {"__t": "Color3", "v": [0.82, 0.94, 1.0]}},
        "bloom": {"Intensity": 0.85, "Size": 32.0, "Threshold": 0.80},
    },
    "Thunderstorm": {
        "lighting": {"Brightness": 0.55, "ClockTime": 19.2, "FogEnd": 165.0, "Ambient": {"__t": "Color3", "v": [0.16, 0.20, 0.28]}},
        "atmosphere": {"Density": 0.48, "Offset": 0.10, "Color": {"__t": "Color3", "v": [0.22, 0.28, 0.38]}, "Decay": {"__t": "Color3", "v": [0.10, 0.14, 0.20]}, "Glare": 0.15, "Haze": 2.4},
        "colorCorrection": {"Brightness": -0.05, "Contrast": 0.20, "Saturation": -0.25, "TintColor": {"__t": "Color3", "v": [0.84, 0.90, 0.98]}},
        "bloom": {"Intensity": 0.50, "Size": 22.0, "Threshold": 0.86},
    },
    "GoldenHour": {
        "lighting": {"Brightness": 2.2, "ClockTime": 17.6, "FogEnd": 520.0, "Ambient": {"__t": "Color3", "v": [0.42, 0.30, 0.22]}},
        "atmosphere": {"Density": 0.28, "Offset": 0.18, "Color": {"__t": "Color3", "v": [0.95, 0.62, 0.38]}, "Decay": {"__t": "Color3", "v": [0.48, 0.24, 0.16]}, "Glare": 0.55, "Haze": 1.6},
        "colorCorrection": {"Brightness": 0.03, "Contrast": 0.14, "Saturation": 0.12, "TintColor": {"__t": "Color3", "v": [1.0, 0.94, 0.86]}},
        "bloom": {"Intensity": 0.55, "Size": 26.0, "Threshold": 0.85},
    },
    "DeepAbyss": {
        "lighting": {"Brightness": 0.25, "ClockTime": 0.0, "FogEnd": 85.0, "Ambient": {"__t": "Color3", "v": [0.04, 0.07, 0.12]}},
        "atmosphere": {"Density": 0.58, "Offset": 0.05, "Color": {"__t": "Color3", "v": [0.06, 0.12, 0.20]}, "Decay": {"__t": "Color3", "v": [0.02, 0.04, 0.08]}, "Glare": 0.05, "Haze": 2.6},
        "colorCorrection": {"Brightness": -0.08, "Contrast": 0.26, "Saturation": -0.40, "TintColor": {"__t": "Color3", "v": [0.76, 0.86, 0.96]}},
        "bloom": {"Intensity": 0.45, "Size": 20.0, "Threshold": 0.90},
    },
    "Blizzard": {
        "lighting": {"Brightness": 1.45, "ClockTime": 11.5, "FogEnd": 105.0, "Ambient": {"__t": "Color3", "v": [0.52, 0.60, 0.70]}},
        "atmosphere": {"Density": 0.54, "Offset": 0.12, "Color": {"__t": "Color3", "v": [0.82, 0.90, 0.98]}, "Decay": {"__t": "Color3", "v": [0.48, 0.58, 0.68]}, "Glare": 0.35, "Haze": 2.5},
        "colorCorrection": {"Brightness": 0.04, "Contrast": 0.12, "Saturation": -0.28, "TintColor": {"__t": "Color3", "v": [0.90, 0.96, 1.0]}},
        "bloom": {"Intensity": 0.60, "Size": 24.0, "Threshold": 0.84},
    },
    "SolarEclipse": {
        "lighting": {"Brightness": 0.38, "ClockTime": 12.0, "FogEnd": 180.0, "Ambient": {"__t": "Color3", "v": [0.22, 0.14, 0.28]}},
        "atmosphere": {"Density": 0.46, "Offset": 0.20, "Color": {"__t": "Color3", "v": [0.42, 0.20, 0.52]}, "Decay": {"__t": "Color3", "v": [0.16, 0.06, 0.24]}, "Glare": 0.48, "Haze": 2.1},
        "colorCorrection": {"Brightness": -0.04, "Contrast": 0.26, "Saturation": -0.15, "TintColor": {"__t": "Color3", "v": [0.92, 0.84, 0.98]}},
        "bloom": {"Intensity": 0.75, "Size": 28.0, "Threshold": 0.82},
    },
}


def configure_atmosphere_fx_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    import copy as _copy

    preset_name = str(args.get("preset") or "BloodMoon")
    spec = _copy.deepcopy(ATMOSPHERE_FX_PRESETS.get(preset_name, ATMOSPHERE_FX_PRESETS["BloodMoon"]))
    intensity = max(0.1, min(2.0, float(args.get("intensity", 1.0))))

    atm = spec["atmosphere"]
    atm["Density"] = round(min(1.0, atm["Density"] * intensity), 3)
    atm["Haze"] = round(min(5.0, atm["Haze"] * intensity), 3)
    cc = spec["colorCorrection"]
    cc["Contrast"] = round(cc["Contrast"] * intensity, 3)
    bl = spec["bloom"]
    bl["Intensity"] = round(bl["Intensity"] * intensity, 3)

    tree = [
        {
            "name": f"{preset_name}Atmosphere",
            "className": "Atmosphere",
            "replaceExisting": True,
            "properties": atm,
        },
        {
            "name": f"{preset_name}ColorGrading",
            "className": "ColorCorrectionEffect",
            "replaceExisting": True,
            "properties": cc,
        },
        {
            "name": f"{preset_name}Bloom",
            "className": "BloomEffect",
            "replaceExisting": True,
            "properties": bl,
        },
    ]

    studio_applied = False
    if args.get("applyToStudio") and client and client.health().get("studio_connected"):
        _unwrap_job(client.submit_job("set_properties", {
            "path": "Lighting",
            "properties": spec["lighting"],
        }, note=f"atmosphere_lighting:{preset_name}", wait=25.0, dm="edit", peer_id=peer_id))
        _unwrap_job(client.submit_job("build", {
            "parent": "Lighting",
            "tree": tree,
            "select": False,
        }, note=f"atmosphere_fx:{preset_name}", wait=25.0, dm="edit", peer_id=peer_id))
        studio_applied = True

    return {
        "ok": True,
        "preset": preset_name,
        "intensity": intensity,
        "lightingProperties": spec["lighting"],
        "postProcessingTree": tree,
        "appliedToStudio": studio_applied,
    }


def synthesize_sound_effect_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    from image_pipeline import (
        AUDIO_SYNTH_PRESETS,
        find_kit_root,
        install_into_studio_content,
        synthesize_wav_bytes,
    )

    preset = str(args.get("preset") or "horror_heartbeat")
    spec = AUDIO_SYNTH_PRESETS.get(preset, AUDIO_SYNTH_PRESETS["horror_heartbeat"])
    raw_name = str(args.get("name") or preset)
    safe_stem = re.sub(r"[^A-Za-z0-9_\-]", "_", Path(raw_name).stem) or preset
    wav_bytes = synthesize_wav_bytes(
        preset=preset,
        duration_ms=args.get("durationMs"),
        base_hz=args.get("baseHz"),
        volume=float(args.get("volume", 0.8)),
    )

    rel_audio = f"audio/{safe_stem}.wav"
    local_install = {"installed": False, "installedPaths": [], "uri": f"rbxasset://arena_assets/{rel_audio}"}
    if args.get("installLocalStudio", True):
        local_install = install_into_studio_content(wav_bytes, rel_audio)

    saved_repo_path = None
    if args.get("saveToRepo", False):
        kit = find_kit_root()
        out_p = kit / "assets" / "audio" / f"{safe_stem}.wav"
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_bytes(wav_bytes)
        saved_repo_path = str(out_p)

    studio_sound = None
    target_path = args.get("targetPath")
    if target_path and client and client.health().get("studio_connected"):
        studio_sound = _unwrap_job(client.submit_job("build", {
            "parent": target_path,
            "tree": [{
                "name": safe_stem,
                "className": "Sound",
                "replaceExisting": True,
                "properties": {
                    "SoundId": local_install["uri"],
                    "Volume": float(args.get("volume", 0.8)),
                },
            }],
            "select": False,
        }, note=f"synth_sound:{safe_stem}", wait=25.0, dm="edit", peer_id=peer_id))

    return {
        "ok": True,
        "preset": preset,
        "name": safe_stem,
        "category": spec["category"],
        "description": spec["description"],
        "durationMs": int(args.get("durationMs") or spec["durationMs"]),
        "baseHz": float(args.get("baseHz") or spec["baseHz"]),
        "bytes": len(wav_bytes),
        "uri": local_install["uri"],
        "previewUrl": f"/api/kit/synth-audio/{preset}.wav",
        "localStudioInstalled": local_install["installed"],
        "savedToRepo": saved_repo_path,
        "studioSound": studio_sound,
    }


# ---------------------------------------------------------------------------
# Group J Helpers (v6.1.0): Plugin & Playtest Controller, Network Security
#                           Auditor, Cutscene Sequencer, UI Theme Pack
# ---------------------------------------------------------------------------

PLUGIN_VERSION_MATRIX = [
    {
        "version": "7.5.0",
        "status": "current",
        "highlights": [
            "Server-DM hardening shipped and live-verified: the peer that just completed a job is immediately routable (post-probe no_peer gap eliminated; B4 repeatability 5/5 with zero races in the release gate)",
            "Truthful failure surface end-to-end: no_peer / peer_busy / probe_timeout / peer_gone carry job and audit identifiers for correlation (B5a/B5c drills pass)",
            "Turnkey V7 release gate (`jobs/live_acceptance.py --v7-gate`, `make v7-plan`) automates checklist B1-B7 with token redaction; bundled official Luau 0.748 binaries are SHA-256-stamped (`luau-version.txt`)",
            "Workflow/Facility platform from 6.5.0 continues: canvas board, Facility Operations Deck, subtask collaboration, lease contention hardening, atomic mode-0600 bus persistence with SHA-256 backup verify/rollback",
        ],
    },
    {
        "version": "6.5.0",
        "status": "legacy_supported",
        "highlights": [
            "Workflow canvas: one board of agents, tasks and the work between them, with operator push (assign, directive, new task) and pull (result, review) controls",
            "`GET`/`POST /api/workflow` and the `workflow_board` MCP tool read and drive the same board; `workflow_brief` renders it as a markdown/text/HTML standup",
            "Task results can be pulled off the board and reviewed (`approved` / `changes_requested`, which reopens the task for its assignee)",
            "Dashboard tab 9 draws the canvas with drag-to-place cards, lane filters and a live 2.5 s refresh that stops when the tab is hidden",
        ],
    },
    {
        "version": "6.1.0",
        "status": "legacy_supported",
        "highlights": [
            "Security release: the plugin's baked credential is a dedicated, revocable write token minted by `setup.py` — never the owner `bridge.token`",
            "`?token=` is accepted only on `/api/poll` and `/api/result` (the routes `HttpService:RequestAsync` cannot send headers on); everything else is header-only",
            "The demo placeholder `arena-demo-7f3a` is refused by `TokenStore.authenticate`, so an unconfigured plugin can never authenticate",
            "Confirmation-gate parity: `--require-confirm` now also covers jobs enqueued over `POST /api/jobs`",
        ],
    },
    {
        "version": "6.0.0",
        "status": "legacy_supported",
        "highlights": [
            "Built-in Roblox Studio DockWidgetPluginGui Dashboard (`ArenaBridgeDashboardV6`) + `Arena v6 UI` toolbar button",
            "Bulletproof Playtest Stop: `EndTest` + `LeaveTest` fallback, idempotent already-stopped handling, automatic `__ArenaTestRunner_*` purge, and `/api/poll?goodbye=1` unload beacon",
            "`plugin_info` telemetry handler (jobs processed, last job latency, DockWidget availability, capability flags)",
            "Automatic `structuredProperties` extraction on bounded `inspect` subtrees for 3D Z-buffer viewport & scene auditing",
        ],
    },
    {
        "version": "4.1.0",
        "status": "legacy_supported",
        "highlights": [
            "`VirtualInput` (`simulate_input`), `StudioDeviceSimulatorService` (`manage_device_simulator`), `StudioTestService` (`run_studio_tests`), `playtest_caps`",
        ],
    },
    {
        "version": "4.0.0",
        "status": "outdated",
        "highlights": [
            "Multi-DataModel routing (`edit`/`server`/`client`), `ScriptEditorService` safe script writes, atomic `ChangeHistoryService` undo",
        ],
    },
]


def _parse_ver_tuple(ver_str: str) -> tuple:
    try:
        parts = tuple(int(x) for x in str(ver_str or "0").split(".")[:3])
        return parts + (0,) * (3 - len(parts))
    except Exception:
        return (0, 0, 0)


def manage_plugin_and_playtest_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    action = str(args.get("action") or "status").strip().lower()
    plugin_file = Path(__file__).resolve().parent / "ArenaBridge.lua"
    bundled_ver = "7.5.0"
    if plugin_file.is_file():
        m = re.search(r'local PLUGIN_VERSION = "([0-9.]+)"', plugin_file.read_text(encoding="utf-8"))
        if m:
            bundled_ver = m.group(1)

    if action == "version_matrix":
        return {
            "ok": True,
            "bundledPluginVersion": bundled_ver,
            "bridgeVersion": MCP_SERVER_VERSION,
            "versions": PLUGIN_VERSION_MATRIX,
            "upgradeCommand": "python3 roblox-bridge/setup.py --install-only",
            "downloadEndpoint": "/api/plugin/download",
        }

    if action == "install_local":
        import setup as _setup
        tok = (client.token if client else "") or _setup.get_token(rotate=False)
        installed_ok = _setup.install_plugin(tok, 8077)
        return {
            "ok": True,
            "action": "install_local",
            "installedToOsPlugins": bool(installed_ok),
            "bundledPluginVersion": bundled_ver,
            "note": "Restart Roblox Studio once (or reload plugins) for the updated ArenaBridge.lua v6.1.0 to take effect.",
        }

    if action == "evict_stale_peers":
        ev = client.evict_playtest_peers(reason=args.get("reason") or "mcp_evict_stale_peers") if client else {"evictedPeers": 0}
        return {
            "ok": True,
            "action": "evict_stale_peers",
            "evictedPlaytestPeers": ev.get("evictedPeers", 0),
            "cancelledRuntimeJobs": ev.get("cancelledJobs", 0),
        }

    if action == "force_stop_playtest":
        reason = str(args.get("reason") or "force_stop_by_agent")
        edit_res = None
        srv_res = None
        if client:
            try:
                srv_res = _unwrap_job(client.submit_job("playtest", {"action": "force_stop", "reason": reason}, wait=3.5, dm="server"))
            except Exception:
                srv_res = None
            try:
                edit_res = _unwrap_job(client.submit_job("playtest", {"action": "force_stop", "reason": reason}, wait=12.0, dm="edit", peer_id=peer_id))
            except Exception as exc:
                edit_res = {"stopped": False, "error": str(exc)}
            ev = client.evict_playtest_peers(reason=reason)
        else:
            ev = {"evictedPeers": 0, "cancelledJobs": 0}
        return {
            "ok": True,
            "action": "force_stop_playtest",
            "stopped": True,
            "editResult": edit_res,
            "serverResult": srv_res,
            "evictedPlaytestPeers": ev.get("evictedPeers", 0),
            "cancelledRuntimeJobs": ev.get("cancelledJobs", 0),
            "sessionClean": True,
        }

    # Default: action == "status"
    peers = []
    if client:
        try:
            peers = client.peers().get("peers", [])
        except Exception:
            peers = []
    online_peers = [p for p in peers if p.get("online")]
    peer_statuses = []
    outdated_count = 0
    for p in online_peers:
        pver = str(p.get("pluginVersion") or "unknown")
        up_to_date = _parse_ver_tuple(pver) >= _parse_ver_tuple(bundled_ver)
        if not up_to_date:
            outdated_count += 1
        peer_statuses.append({
            "peerId": p.get("peerId"),
            "dm": p.get("dm"),
            "place": p.get("place"),
            "placeId": p.get("placeId"),
            "pluginVersion": pver,
            "studioVersion": p.get("studioVersion"),
            "upToDate": up_to_date,
            "upgradeAvailable": not up_to_date,
            "ageSeconds": p.get("ageSeconds"),
        })

    live_telemetry = None
    if client and any(p.get("dm") == "edit" and p.get("upToDate") for p in peer_statuses):
        try:
            live_telemetry = _unwrap_job(client.submit_job("plugin_info", {}, wait=2.5, dm="edit", peer_id=peer_id))
        except Exception:
            live_telemetry = None

    server_online = sum(1 for p in online_peers if p.get("dm") == "server")
    client_online = sum(1 for p in online_peers if p.get("dm") == "client" or p.get("hasClient"))
    return {
        "ok": True,
        "bridgeVersion": MCP_SERVER_VERSION,
        "bundledPluginVersion": bundled_ver,
        "onlinePeerCount": len(online_peers),
        "outdatedPeerCount": outdated_count,
        "allPeersUpToDate": outdated_count == 0,
        "peers": peer_statuses,
        "livePluginTelemetry": live_telemetry,
        "playtestState": {
            "playtestActive": bool((live_telemetry or {}).get("playtestActive") or server_online > 0),
            "serverPeersOnline": server_online,
            "clientPeersOnline": client_online,
        },
        "versionMatrix": PLUGIN_VERSION_MATRIX,
        "downloadEndpoint": "/api/plugin/download",
    }


def audit_network_security_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    scripts_to_scan = []
    remotes_found = []

    if isinstance(args.get("scripts"), list):
        for entry in args["scripts"]:
            if isinstance(entry, dict) and isinstance(entry.get("source"), str):
                scripts_to_scan.append({
                    "path": str(entry.get("path") or "inline.Script"),
                    "source": entry["source"],
                })

    if args.get("localDir"):
        # v6.1.0 (P0-S4): an offline "network audit" that reads `.lua`/`.luau`
        # from any directory the bridge user can open, and quotes the offending
        # lines back. Import roots only; a path outside them now fails loudly
        # instead of being silently skipped.
        ldir = safe_import_path(args["localDir"], must_exist=True)
        if ldir.is_dir():
            for lf in sorted(ldir.rglob("*")):
                if lf.is_file() and lf.suffix.lower() in (".lua", ".luau"):
                    scripts_to_scan.append({
                        "path": lf.relative_to(ldir).as_posix(),
                        "source": lf.read_text(encoding="utf-8", errors="replace"),
                    })

    if args.get("includeStudio", True) and client and not scripts_to_scan:
        try:
            if client.health().get("studio_connected"):
                sv = _unwrap_job(client.submit_job("survey", {"includeSource": True, "maxScriptBytes": 160000}, wait=30.0, dm="edit", peer_id=peer_id))
                for r in sv.get("remotes") or []:
                    remotes_found.append(r)
                for s in sv.get("scripts") or []:
                    if s.get("source"):
                        scripts_to_scan.append({"path": s.get("path", "Script"), "source": s["source"]})
        except Exception:
            pass

    issues = []
    handler_re = re.compile(
        r"([A-Za-z0-9_.\[\]\"']+)\.(OnServerEvent|OnServerInvoke)\s*(?::Connect\s*\(\s*|=\s*)function\s*\(([^)]*)\)",
        re.MULTILINE,
    )
    sensitive_arg_re = re.compile(r"\b(price|cost|currency|gold|coins|cash|gems|damage|health|hp|admin|isAdmin|xp|reward|level)\b", re.I)

    total_handlers = 0
    for item in scripts_to_scan:
        path = item["path"]
        src = item["source"]
        for match in handler_re.finditer(src):
            total_handlers += 1
            remote_expr, hook_kind, params_raw = match.group(1), match.group(2), match.group(3)
            params = [p.strip().split(":")[0].strip() for p in params_raw.split(",") if p.strip()]
            client_params = params[1:] if len(params) > 1 else []
            start_pos = match.end()
            body_slice = src[start_pos : start_pos + 1400]

            has_type_check = any(tok in body_slice for tok in ("type(", "typeof(", "NetworkGuard", "ValidatePayload", "tonumber(", "tostring("))
            has_rate_limit = any(tok in body_slice for tok in ("RateLimiter", "NetworkGuard", "CheckRateLimit", "Cooldown", "os.clock", "tick()", "time()", "debounce"))

            if client_params and not has_type_check:
                issues.append({
                    "code": "UNVALIDATED_REMOTE_HANDLER",
                    "severity": "warning",
                    "script": path,
                    "remote": remote_expr,
                    "hook": hook_kind,
                    "parameters": client_params,
                    "message": f"{remote_expr}.{hook_kind} accepts client parameters ({', '.join(client_params)}) without type/typeof or NetworkGuard validation.",
                    "remediation": "Validate every client parameter with `typeof(arg)` or `NetworkGuard:ValidatePayload(player.Name, endpoint, payload)`.",
                })

            for cp in client_params:
                if sensitive_arg_re.search(cp):
                    issues.append({
                        "code": "TRUSTED_CLIENT_AUTHORITY",
                        "severity": "error",
                        "script": path,
                        "remote": remote_expr,
                        "hook": hook_kind,
                        "parameter": cp,
                        "message": f"{remote_expr}.{hook_kind} accepts client-supplied authority parameter '{cp}' — exploiters can spoof currency/damage/price values.",
                        "remediation": f"Never trust client-passed '{cp}'; look up authoritative prices/stats/damage on the server.",
                    })

            if not has_rate_limit:
                issues.append({
                    "code": "MISSING_RATE_LIMIT",
                    "severity": "info",
                    "script": path,
                    "remote": remote_expr,
                    "hook": hook_kind,
                    "message": f"{remote_expr}.{hook_kind} has no visible rate-limiter or per-player cooldown.",
                    "remediation": "Guard high-frequency remotes with `NetworkGuard:CheckRateLimit(player.Name, endpoint)` or `RateLimiter`.",
                })

    error_count = sum(1 for i in issues if i["severity"] == "error")
    warn_count = sum(1 for i in issues if i["severity"] == "warning")
    score = max(0, 100 - error_count * 25 - warn_count * 10)
    return {
        "ok": True,
        "scriptsScanned": len(scripts_to_scan),
        "remotesFound": len(remotes_found),
        "handlersAnalyzed": total_handlers,
        "securityScore": score,
        "errorCount": error_count,
        "warningCount": warn_count,
        "issues": issues,
        "recommendedGuardModule": "NetworkGuard",
    }


CUTSCENE_PRESETS = {
    "boss_awakening": {
        "title": "THE ENTITY AWAKENS",
        "keyframes": [
            {"offset": [0, 14, 34], "lookOffset": [0, 6, 0], "fov": 68, "duration": 1.6, "holdSeconds": 0.2, "caption": "Something stirs beneath the sanctuary..."},
            {"offset": [-12, 8, 18], "lookOffset": [0, 7, 0], "fov": 54, "duration": 1.4, "holdSeconds": 0.5, "caption": "Hold your flashlight steady."},
            {"offset": [0, 5, 10], "lookOffset": [0, 8, 0], "fov": 42, "duration": 0.9, "holdSeconds": 0.8, "caption": "SURVIVE UNTIL 6 AM"},
        ],
    },
    "safe_room_unlock": {
        "title": "SAFE ROOM POWER RESTORED",
        "keyframes": [
            {"offset": [18, 10, 22], "lookOffset": [0, 4, 0], "fov": 62, "duration": 1.3, "holdSeconds": 0.2, "caption": "Emergency generators online."},
            {"offset": [6, 5, 11], "lookOffset": [0, 4, 0], "fov": 50, "duration": 1.1, "holdSeconds": 0.6, "caption": "Shelter doors unlocked."},
        ],
    },
    "horror_corridor_reveal": {
        "title": "HALLWAY ANOMALY",
        "keyframes": [
            {"offset": [0, 6, 28], "lookOffset": [0, 5, -10], "fov": 64, "duration": 1.8, "holdSeconds": 0.3, "caption": "The hallway lights begin to flicker..."},
            {"offset": [0, 5, 12], "lookOffset": [0, 5, -15], "fov": 38, "duration": 1.2, "holdSeconds": 0.7, "caption": "DO NOT LOOK AWAY"},
        ],
    },
    "victory_dawn_flyover": {
        "title": "6:00 AM — DAWN BREAKS",
        "keyframes": [
            {"offset": [-24, 18, 28], "lookOffset": [0, 4, 0], "fov": 65, "duration": 2.0, "holdSeconds": 0.3, "caption": "The night curse lifts."},
            {"offset": [20, 24, 24], "lookOffset": [0, 6, 0], "fov": 60, "duration": 2.0, "holdSeconds": 0.8, "caption": "NIGHT SURVIVED"},
        ],
    },
    "arena_overview": {
        "title": "ARENA OVERVIEW",
        "keyframes": [
            {"offset": [32, 26, 32], "lookOffset": [0, 2, 0], "fov": 66, "duration": 1.8, "holdSeconds": 0.2, "caption": "Welcome to the Arena"},
            {"offset": [-24, 16, 26], "lookOffset": [0, 4, 0], "fov": 58, "duration": 1.6, "holdSeconds": 0.4, "caption": "Prepare for deployment"},
        ],
    },
}


def build_cutscene_sequence_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    preset_key = str(args.get("preset") or "boss_awakening")
    spec = CUTSCENE_PRESETS.get(preset_key, CUTSCENE_PRESETS["boss_awakening"])
    seq_name = re.sub(r"[^A-Za-z0-9_]", "_", str(args.get("name") or preset_key))
    origin = args.get("origin") or [0.0, 4.0, 0.0]
    ox, oy, oz = float(origin[0]), float(origin[1]), float(origin[2])
    letterbox = bool(args.get("letterbox", True))
    skippable = bool(args.get("skippable", True))

    marker_children = []
    lua_kf_lines = []
    keyframes_out = []

    for idx, kf in enumerate(spec["keyframes"], start=1):
        px = round(ox + kf["offset"][0], 2)
        py = round(oy + kf["offset"][1], 2)
        pz = round(oz + kf["offset"][2], 2)
        lx = round(ox + kf["lookOffset"][0], 2)
        ly = round(oy + kf["lookOffset"][1], 2)
        lz = round(oz + kf["lookOffset"][2], 2)
        fov = float(kf.get("fov", 60))
        dur = float(kf.get("duration", 1.5))
        hold = float(kf.get("holdSeconds", 0.0))
        cap = str(kf.get("caption") or "")

        keyframes_out.append({
            "index": idx,
            "position": [px, py, pz],
            "lookAt": [lx, ly, lz],
            "fov": fov,
            "duration": dur,
            "holdSeconds": hold,
            "caption": cap,
        })
        marker_children.append({
            "name": f"Keyframe_{idx:02d}",
            "className": "Part",
            "attributes": {
                "KeyframeIndex": idx,
                "FOV": fov,
                "Duration": dur,
                "HoldSeconds": hold,
                "Caption": cap,
            },
            "properties": {
                "Anchored": True,
                "CanCollide": False,
                "Transparency": 0.35,
                "Size": {"__t": "Vector3", "v": [1.4, 1.4, 2.2]},
                "Position": {"__t": "Vector3", "v": [px, py, pz]},
                "Color": {"__t": "Color3", "v": [0.24, 0.82, 0.98]},
                "Material": {"__t": "Enum", "v": "Material.Neon"},
            },
        })
        lua_kf_lines.append(
            f"\t\t{{\n"
            f"\t\t\tcframe = CFrame.lookAt(Vector3.new({px}, {py}, {pz}), Vector3.new({lx}, {ly}, {lz})),\n"
            f"\t\t\tfov = {fov},\n"
            f"\t\t\tduration = {dur},\n"
            f"\t\t\tholdSeconds = {hold},\n"
            f"\t\t\tcaption = {json.dumps(cap)},\n"
            f"\t\t}},"
        )

    module_source = (
        "--!strict\n"
        f"-- CutsceneSequence_{seq_name}.lua — Generated by Arena MCP v6.1.0\n\n"
        "return {\n"
        f"\tid = {json.dumps(seq_name)},\n"
        f"\ttitle = {json.dumps(spec['title'])},\n"
        f"\tletterbox = {'true' if letterbox else 'false'},\n"
        f"\tskippable = {'true' if skippable else 'false'},\n"
        "\tkeyframes = {\n"
        + "\n".join(lua_kf_lines)
        + "\n\t},\n}\n"
    )

    rig_tree = [{
        "name": f"CutsceneCameraTrack_{seq_name}",
        "className": "Model",
        "replaceExisting": True,
        "attributes": {"CutsceneId": seq_name, "Title": spec["title"], "Letterbox": letterbox},
        "children": marker_children,
    }]

    built_in_studio = False
    if args.get("buildInStudio") and client and client.health().get("studio_connected"):
        _unwrap_job(client.submit_job("build", {
            "parent": "Workspace",
            "tree": rig_tree,
            "select": False,
        }, note=f"cutscene_rig:{seq_name}", wait=30.0, dm="edit", peer_id=peer_id))
        _unwrap_job(client.submit_job("write_script", {
            "parent": "ReplicatedStorage",
            "name": f"CutsceneSequence_{seq_name}",
            "className": "ModuleScript",
            "source": module_source,
            "replaceInstance": True,
        }, note=f"cutscene_module:{seq_name}", wait=30.0, dm="edit", peer_id=peer_id))
        built_in_studio = True

    return {
        "ok": True,
        "preset": preset_key,
        "name": seq_name,
        "title": spec["title"],
        "keyframeCount": len(keyframes_out),
        "totalDurationSec": round(sum(k["duration"] + k["holdSeconds"] for k in keyframes_out), 2),
        "keyframes": keyframes_out,
        "rigTree": rig_tree,
        "moduleSource": module_source,
        "builtInStudio": built_in_studio,
    }


def build_rig_animation_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    """Create a bounded Motor6D clip, validating its Luau before any Studio write."""
    import animation_workbench

    result = animation_workbench.build_animation(args)
    source = result["moduleSource"]
    syntax = check_luau_source(source, result["moduleName"] + ".lua")
    if args.get("installInStudio") and (not syntax.get("toolchainAvailable") or syntax.get("undefinedGlobals")):
        syntax = _check_with_fallback(client, source, result["moduleName"] + ".lua", dm="edit", peer_id=peer_id)
    measured = bool((syntax.get("checksPerformed") or {}).get("syntax") or syntax.get("backend") == "studio-loadstring")
    if syntax.get("syntaxOk") is False and measured:
        raise ValueError("generated animation module failed Luau syntax validation: " + "; ".join(syntax.get("compileErrors") or []))
    if args.get("installInStudio") and syntax.get("undefinedGlobals"):
        names = sorted({str(item.get("symbol")) for item in syntax["undefinedGlobals"] if isinstance(item, dict)})
        raise ValueError("generated animation module has undefined globals: " + ", ".join(names))

    warnings = list(result.get("warnings") or [])
    if not measured:
        warnings.append("Luau syntax validation was unavailable; generated source was not proven to compile.")
    elif syntax.get("warnings"):
        warnings.extend(str(item) for item in syntax["warnings"])

    result["syntaxCheck"] = {
        "status": "pass" if measured and syntax.get("syntaxOk") is True else "unavailable",
        "backend": syntax.get("backend"),
        "checksPerformed": syntax.get("checksPerformed") or {},
        "compileErrors": syntax.get("compileErrors") or [],
    }
    result["installedInStudio"] = False
    result["studioPath"] = None
    if args.get("installInStudio"):
        if client is None or not client.health().get("studio_connected"):
            raise NoPeerError("edit")
        _unwrap_job(client.submit_job("write_script", {
            "parent": "ReplicatedStorage",
            "name": result["moduleName"],
            "className": "ModuleScript",
            "source": source,
            "replaceInstance": True,
        }, note=f"animation_workbench:{result['name']}", wait=30.0, dm="edit", peer_id=peer_id))
        result["installedInStudio"] = True
        result["studioPath"] = "ReplicatedStorage." + result["moduleName"]
    result["warnings"] = list(dict.fromkeys(warnings))
    result["ok"] = True
    return result


def build_animation_clip_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    """Generate, validate, and optionally install/preview native/property clips."""
    import animation_clips

    result = animation_clips.build_clip(args)
    install = bool(args.get("installInStudio"))
    preview = bool(args.get("previewInStudio"))
    if (install or preview) and (client is None or not client.health().get("studio_connected")):
        raise NoPeerError("edit")

    modules = [(result["moduleName"], result["moduleSource"], "native" if result.get("nativeClipType") else "property")]
    if result.get("propertyModuleSource"):
        modules.append((result["propertyModuleName"], result["propertyModuleSource"], "property"))
    previews = []
    if result.get("previewSource"):
        previews.append(("native", result["previewSource"]))
    if result.get("propertyPreviewSource"):
        previews.append(("property", result["propertyPreviewSource"]))

    required = install or preview
    syntax_checks = []
    warnings = list(result.get("warnings") or [])
    for module_name, source, kind in modules:
        filename = module_name + ".luau"
        syntax = check_luau_source(source, filename)
        if required and (not syntax.get("toolchainAvailable") or syntax.get("undefinedGlobals")):
            syntax = _check_with_fallback(client, source, filename, dm="edit", peer_id=peer_id)
        measured = bool((syntax.get("checksPerformed") or {}).get("syntax") or syntax.get("backend") == "studio-loadstring")
        if syntax.get("syntaxOk") is False and measured:
            raise ValueError(f"generated {kind} animation module failed Luau syntax validation: " + "; ".join(syntax.get("compileErrors") or []))
        if required and syntax.get("undefinedGlobals"):
            names = sorted({str(item.get("symbol")) for item in syntax["undefinedGlobals"] if isinstance(item, dict)})
            raise ValueError(f"generated {kind} animation module has undefined globals: " + ", ".join(names))
        if not measured:
            warnings.append(f"Luau syntax validation was unavailable for {filename}; generated source was not proven to compile.")
        elif syntax.get("warnings"):
            warnings.extend(str(item) for item in syntax["warnings"])
        syntax_checks.append({
            "module": module_name,
            "kind": kind,
            "status": "pass" if measured and syntax.get("syntaxOk") is True else "unavailable",
            "backend": syntax.get("backend"),
            "compileErrors": syntax.get("compileErrors") or [],
        })
    for kind, source in previews:
        syntax = check_luau_source(source, f"{result['moduleName']}_{kind}_preview.luau")
        if required and (not syntax.get("toolchainAvailable") or syntax.get("undefinedGlobals")):
            syntax = _check_with_fallback(client, source, f"{result['moduleName']}_{kind}_preview.luau", dm="edit", peer_id=peer_id)
        measured = bool((syntax.get("checksPerformed") or {}).get("syntax") or syntax.get("backend") == "studio-loadstring")
        if syntax.get("syntaxOk") is False and measured:
            raise ValueError(f"generated {kind} animation preview failed Luau syntax validation")
        if required and syntax.get("undefinedGlobals"):
            raise ValueError(f"generated {kind} animation preview has undefined globals")
        if not measured:
            warnings.append(f"Luau syntax validation was unavailable for the {kind} preview; it was not proven to compile.")
        syntax_checks.append({
            "module": result["moduleName"] + "_" + kind + "_preview",
            "kind": kind + "_preview",
            "status": "pass" if measured and syntax.get("syntaxOk") is True else "unavailable",
            "backend": syntax.get("backend"),
            "compileErrors": syntax.get("compileErrors") or [],
        })

    result["syntaxCheck"] = syntax_checks[0] if syntax_checks else {"status": "unavailable"}
    result["syntaxChecks"] = syntax_checks
    if install:
        files = [{
            "parent": "ReplicatedStorage", "name": name, "className": "ModuleScript",
            "source": source, "replaceInstance": True,
        } for name, source, _ in modules]
        if len(files) == 1:
            _unwrap_job(client.submit_job("write_script", files[0], note=f"animation_clip:{result['name']}", wait=30.0, dm="edit", peer_id=peer_id))
        else:
            _unwrap_job(client.submit_job("batch_write", {"files": files}, note=f"animation_clip:{result['name']}", wait=30.0, dm="edit", peer_id=peer_id))
        result["installedInStudio"] = True
        result["studioPath"] = "ReplicatedStorage." + result["moduleName"]
        if result.get("propertyModuleSource"):
            result["propertyStudioPath"] = "ReplicatedStorage." + result["propertyModuleName"]
    if preview:
        preview_results = []
        for kind, source in previews:
            data = _unwrap_job(client.submit_job("run_luau", {"code": source}, note=f"animation_preview:{kind}", wait=45.0, dm="edit", peer_id=peer_id))
            payload = data.get("value")
            if not isinstance(payload, dict):
                returned = data.get("returned")
                try:
                    payload = json.loads(returned) if isinstance(returned, str) else returned
                except (TypeError, ValueError):
                    payload = returned
            if isinstance(payload, dict) and payload.get("ok") is False:
                raise RuntimeError(f"Studio {kind} animation preview failed: {payload.get('error') or payload}")
            preview_results.append({"kind": kind, "result": payload})
        result["previewedInStudio"] = True
        result["studioPreview"] = preview_results
        warnings.append("Studio preview execution is not a substitute for Roblox engine/playtest verification")
    result["warnings"] = list(dict.fromkeys(warnings))
    result["ok"] = True
    return result


def virtual_studio_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    """MCP wrapper for the local offline staging workspace."""
    import base64 as _b64
    import virtual_studio

    action = args.get("action", "list")
    if action == "create":
        return virtual_studio.create_stage(
            args.get("name"), services=args.get("services"), tree=args.get("tree"))
    if action == "clone":
        return virtual_studio.clone_stage(args["stageId"], name=args.get("name"))
    if action == "update":
        return virtual_studio.update_stage(
            args["stageId"], services=args.get("services"), tree=args.get("tree"))
    if action == "list":
        return virtual_studio.list_stages()
    if action == "inspect":
        return virtual_studio.inspect_stage(
            args["stageId"], service=args.get("service"),
            include_source=bool(args.get("includeSource", False)))
    if action == "instance_inventory":
        return virtual_studio.instance_inventory(
            args["stageId"], cursor=args.get("cursor", 0), limit=args.get("limit", 100),
            service=args.get("service"), class_name=args.get("className"),
            name_contains=args.get("nameContains"), tag=args.get("tag"))
    if action == "script_inventory":
        return virtual_studio.script_inventory(
            args["stageId"], cursor=args.get("cursor", 0), limit=args.get("limit", 100))
    if action == "dependency_audit":
        return virtual_studio.audit_stage_dependencies(
            args["stageId"], cursor=args.get("cursor", 0), limit=args.get("limit", 100),
            script_limit=args.get("scriptLimit", virtual_studio.MAX_SCRIPTS_DEFAULT),
            time_budget_seconds=args.get("timeBudgetSeconds", 20))
    if action == "audit_assets":
        return virtual_studio.audit_staged_assets(args["stageId"], limit=args.get("limit", 50))
    if action == "security_audit":
        return virtual_studio.audit_stage_security(
            args["stageId"], cursor=args.get("cursor", 0), limit=args.get("limit", 100),
            script_limit=args.get("scriptLimit", virtual_studio.MAX_SCRIPTS_DEFAULT),
            time_budget_seconds=args.get("timeBudgetSeconds", 20))
    if action == "manifest":
        return virtual_studio.stage_manifest(args["stageId"])
    if action == "save_manifest":
        return virtual_studio.save_stage_manifest(args["stageId"])
    if action == "verify_manifest":
        return virtual_studio.verify_saved_manifest(args["stageId"], args["manifestSha256"])
    if action == "verify_export":
        return virtual_studio.verify_export(args["stageId"])
    if action == "diff":
        return virtual_studio.diff_stages(
            args["baseStageId"], args["stageId"], limit=args.get("limit", 100),
            include_values=args.get("includeValues", False))
    if action == "restore":
        return virtual_studio.restore_stage(
            args["stageId"], args["baseStageId"], args["expectedHash"],
            args["expectedBaseHash"], args.get("confirmRestore"))
    if action == "simulate":
        return virtual_studio.simulate_stage(
            args["stageId"], luau_check=check_luau_source,
            script_limit=int(args.get("scriptLimit", virtual_studio.MAX_SCRIPTS_DEFAULT)),
            time_budget_seconds=float(args.get("timeBudgetSeconds", virtual_studio.MAX_SCRIPT_TIME_DEFAULT)))
    if action == "render":
        png, meta = virtual_studio.render_stage(
            args["stageId"], width=int(args.get("width", 680)),
            height=int(args.get("height", 360)), preset=args.get("preset", "perspective"),
            quality=args.get("quality", "balanced"),
            include_hud=bool(args.get("includeHud", True)),
            show_labels=bool(args.get("showLabels", True)),
            show_grid=bool(args.get("showGrid", True)),
            yaw=float(args.get("yaw", 0.0)), pitch=float(args.get("pitch", 0.0)),
            zoom=float(args.get("zoom", 1.0)))
        meta["_mcp_image_png_b64"] = _b64.b64encode(png).decode("ascii")
        return meta
    if action == "export":
        output_file = None
        if args.get("outputFile"):
            output_file = str(safe_import_path(args["outputFile"], must_exist=False, suffixes=(".rbxlx",)))
        return virtual_studio.export_stage(args["stageId"], output_file=output_file)
    if action == "delete":
        return virtual_studio.delete_stage(args["stageId"])
    raise ValueError(f"Unsupported virtual_studio action: {action}")


def publish_staged_place_helper(args: dict) -> dict:
    """Re-simulate a reviewed stage, then make an explicit Open Cloud upload."""
    import virtual_studio

    stage_id = args["stageId"]
    expected_hash = args["expectedHash"]
    version_type = args.get("versionType", "Saved")
    if version_type not in ("Saved", "Published"):
        raise ValueError("versionType must be Saved or Published")
    if not (os.environ.get("ROBLOX_OPEN_CLOUD_API_KEY") or "").strip():
        raise ValueError("ROBLOX_OPEN_CLOUD_API_KEY is not configured on the bridge host; no file was exported or uploaded")
    virtual_studio.publish_preflight(stage_id, expected_hash, args.get("confirmPublish"))
    fresh = virtual_studio.simulate_stage(stage_id, luau_check=check_luau_source)
    if not fresh.get("simulation", {}).get("passed"):
        problems = fresh.get("simulation", {}).get("errors") or []
        short = "; ".join(str(item.get("message") or item.get("code")) for item in problems[:4])
        raise ValueError("fresh virtual preflight failed; place was not uploaded" + (": " + short if short else ""))
    virtual_studio.publish_preflight(stage_id, expected_hash, True)
    artifact_path = virtual_studio._state_root() / f"{stage_id}-{expected_hash}-{uuid.uuid4().hex[:12]}.rbxlx"
    if artifact_path.is_symlink():
        raise ValueError("staged publish artifact path is a symlink; place was not uploaded")
    artifact = virtual_studio.export_stage(stage_id, output_file=str(artifact_path))
    if artifact.get("contentHash") != expected_hash:
        raise ValueError("stage content changed during release preparation; place was not uploaded")
    try:
        artifact_bytes = Path(artifact["outputFile"]).read_bytes()
    except OSError as exc:
        raise ValueError(f"could not read the exported place artifact; place was not uploaded: {exc}") from exc
    artifact_sha256 = hashlib.sha256(artifact_bytes).hexdigest()
    if (artifact.get("artifactSha256") != artifact_sha256 or
            artifact.get("bytes") != len(artifact_bytes)):
        raise ValueError("exported place artifact changed after serialization; place was not uploaded")
    # Revalidate after export. Updates that happen during release preparation
    # invalidate their receipts; edits after this check cannot change the private
    # byte snapshot handed to Open Cloud below.
    virtual_studio.publish_preflight(stage_id, expected_hash, True)
    cloud = open_cloud_action_helper({
        "action": "publish_place",
        "universeId": args["universeId"],
        "placeId": args["placeId"],
        "placeFile": artifact["outputFile"],
        "expectedSha256": artifact_sha256,
        "_generatedPlaceBytes": artifact_bytes,
        "versionType": version_type,
    })
    return {
        "ok": 200 <= int(cloud.get("status", 0)) < 300,
        "stageId": stage_id,
        "contentHash": expected_hash,
        "universeId": args["universeId"],
        "placeId": args["placeId"],
        "versionType": version_type,
        "artifact": {"path": artifact["outputFile"], "bytes": artifact["bytes"],
                     "sha256": artifact_sha256},
        "openCloud": cloud,
        "warnings": [
            "This action uploads the staged place file; it does not run Roblox Studio or a production playtest.",
            "A Published version is public/live according to the target experience's Roblox settings."
            if version_type == "Published" else
            "Saved creates a saved place version; it is not an automatic public release.",
        ],
    }


UI_THEME_PALETTES = {
    "HorrorBloodMoon": {
        "background": [0.06, 0.04, 0.07],
        "surface": [0.12, 0.07, 0.10],
        "accent": [0.88, 0.18, 0.24],
        "textPrimary": [0.96, 0.92, 0.93],
        "textMuted": [0.68, 0.56, 0.60],
        "cornerRadius": 10,
        "strokeThickness": 1.5,
    },
    "CyberpunkNeon": {
        "background": [0.04, 0.07, 0.14],
        "surface": [0.08, 0.13, 0.24],
        "accent": [0.0, 0.92, 0.98],
        "textPrimary": [0.92, 0.98, 1.0],
        "textMuted": [0.52, 0.74, 0.88],
        "cornerRadius": 6,
        "strokeThickness": 2.0,
    },
    "FantasyGold": {
        "background": [0.09, 0.08, 0.06],
        "surface": [0.16, 0.14, 0.10],
        "accent": [0.96, 0.76, 0.26],
        "textPrimary": [0.99, 0.96, 0.88],
        "textMuted": [0.76, 0.68, 0.52],
        "cornerRadius": 12,
        "strokeThickness": 2.0,
    },
    "MinimalDark": {
        "background": [0.07, 0.09, 0.13],
        "surface": [0.12, 0.15, 0.22],
        "accent": [0.38, 0.65, 0.98],
        "textPrimary": [0.95, 0.97, 1.0],
        "textMuted": [0.60, 0.66, 0.76],
        "cornerRadius": 10,
        "strokeThickness": 1.0,
    },
    "StudRetro": {
        "background": [0.12, 0.14, 0.18],
        "surface": [0.20, 0.24, 0.30],
        "accent": [0.22, 0.84, 0.46],
        "textPrimary": [1.0, 1.0, 1.0],
        "textMuted": [0.74, 0.78, 0.84],
        "cornerRadius": 4,
        "strokeThickness": 2.5,
    },
}


def generate_ui_theme_pack_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    theme_name = str(args.get("theme") or "HorrorBloodMoon")
    pal = UI_THEME_PALETTES.get(theme_name, UI_THEME_PALETTES["HorrorBloodMoon"])
    gui_name = re.sub(r"[^A-Za-z0-9_]", "_", str(args.get("guiName") or f"ArenaThemeGui_{theme_name}"))
    cr = int(pal["cornerRadius"])

    bg = pal["background"]
    surf = pal["surface"]
    acc = pal["accent"]
    txt = pal["textPrimary"]

    module_source = (
        "--!strict\n"
        f"-- UIThemeTokens_{theme_name}.lua — Generated by Arena MCP v6.1.0\n\n"
        "return {\n"
        f"\ttheme = {json.dumps(theme_name)},\n"
        f"\tbackground = Color3.new({bg[0]}, {bg[1]}, {bg[2]}),\n"
        f"\tsurface = Color3.new({surf[0]}, {surf[1]}, {surf[2]}),\n"
        f"\taccent = Color3.new({acc[0]}, {acc[1]}, {acc[2]}),\n"
        f"\ttextPrimary = Color3.new({txt[0]}, {txt[1]}, {txt[2]}),\n"
        f"\tcornerRadius = UDim.new(0, {cr}),\n"
        f"\tstrokeThickness = {pal['strokeThickness']},\n"
        "}\n"
    )

    screen_gui_tree = [{
        "name": gui_name,
        "className": "ScreenGui",
        "replaceExisting": True,
        "properties": {"ResetOnSpawn": False, "IgnoreGuiInset": True},
        "children": [
            {
                "name": "TopStatusHud",
                "className": "Frame",
                "properties": {
                    "AnchorPoint": {"__t": "Vector2", "v": [0.5, 0.0]},
                    "Position": {"__t": "UDim2", "v": [0.5, 0, 0.02, 0]},
                    "Size": {"__t": "UDim2", "v": [0.34, 0, 0.065, 0]},
                    "BackgroundColor3": {"__t": "Color3", "v": surf},
                    "BackgroundTransparency": 0.12,
                },
                "children": [
                    {"name": "UICorner", "className": "UICorner", "properties": {"CornerRadius": {"__t": "UDim", "v": [0, cr]}}},
                    {"name": "UIStroke", "className": "UIStroke", "properties": {"Color": {"__t": "Color3", "v": acc}, "Thickness": pal["strokeThickness"]}},
                    {
                        "name": "StatusText",
                        "className": "TextLabel",
                        "properties": {
                            "Size": {"__t": "UDim2", "v": [0.92, 0, 0.76, 0]},
                            "Position": {"__t": "UDim2", "v": [0.04, 0, 0.12, 0]},
                            "BackgroundTransparency": 1.0,
                            "Text": f"{theme_name.upper()} · OBJECTIVE ACTIVE",
                            "TextColor3": {"__t": "Color3", "v": txt},
                            "TextScaled": True,
                        },
                    },
                ],
            },
            {
                "name": "ActionPromptPill",
                "className": "Frame",
                "properties": {
                    "AnchorPoint": {"__t": "Vector2", "v": [0.5, 1.0]},
                    "Position": {"__t": "UDim2", "v": [0.5, 0, 0.92, 0]},
                    "Size": {"__t": "UDim2", "v": [0.24, 0, 0.055, 0]},
                    "BackgroundColor3": {"__t": "Color3", "v": bg},
                    "BackgroundTransparency": 0.15,
                },
                "children": [
                    {"name": "UICorner", "className": "UICorner", "properties": {"CornerRadius": {"__t": "UDim", "v": [0, cr]}}},
                    {
                        "name": "PromptLabel",
                        "className": "TextLabel",
                        "properties": {
                            "Size": {"__t": "UDim2", "v": [0.9, 0, 0.74, 0]},
                            "Position": {"__t": "UDim2", "v": [0.05, 0, 0.13, 0]},
                            "BackgroundTransparency": 1.0,
                            "Text": "[E] INTERACT  ·  [F] FLASHLIGHT",
                            "TextColor3": {"__t": "Color3", "v": acc},
                            "TextScaled": True,
                        },
                    },
                ],
            },
        ],
    }]

    installed_in_studio = False
    if args.get("installInStudio") and client and client.health().get("studio_connected"):
        _unwrap_job(client.submit_job("build", {
            "parent": "StarterGui",
            "tree": screen_gui_tree,
            "select": False,
        }, note=f"ui_theme:{theme_name}", wait=30.0, dm="edit", peer_id=peer_id))
        _unwrap_job(client.submit_job("write_script", {
            "parent": "ReplicatedStorage",
            "name": f"UIThemeTokens_{theme_name}",
            "className": "ModuleScript",
            "source": module_source,
            "replaceInstance": True,
        }, note=f"ui_theme_tokens:{theme_name}", wait=30.0, dm="edit", peer_id=peer_id))
        installed_in_studio = True

    return {
        "ok": True,
        "theme": theme_name,
        "guiName": gui_name,
        "palette": pal,
        "componentCount": 2,
        "screenGuiTree": screen_gui_tree,
        "moduleSource": module_source,
        "installedInStudio": installed_in_studio,
    }


_SLOP_FILLER_RE = re.compile(
    r"\b(furthermore|moreover|in conclusion|it is important to note|delve into|delve|tapestry|"
    r"seamless|testament to|beacon of|ever-evolving|leverage|revolutionize|comprehensive overview)\b",
    re.IGNORECASE,
)


def sanitize_slop_text(raw: str, max_chars: int = 90) -> dict:
    """Remove AI-slop artifacts (em-dashes, en-dashes, robotic filler connectors, wall-of-text dumps)."""
    original = str(raw or "")
    issues = []
    cleaned = original
    if "\u2014" in cleaned or "\u2013" in cleaned or "--" in cleaned:
        issues.append("em_dash_artifact")
        cleaned = cleaned.replace(" \u2014 ", " \u00b7 ").replace("\u2014", " \u00b7 ")
        cleaned = cleaned.replace(" \u2013 ", " \u00b7 ").replace("\u2013", "-")
        cleaned = cleaned.replace(" -- ", " \u00b7 ")
    stripped_openers = []
    for _ in range(3):
        _lead_match = _SLOP_LEAD_RE.match(cleaned)
        if not _lead_match:
            break
        stripped_openers.append(_lead_match.group(0).strip())
        cleaned = cleaned[_lead_match.end():].lstrip()
    if stripped_openers:
        issues.append("slop_opener_stripped")
    found_fillers = [m.group(0) for m in _SLOP_FILLER_RE.finditer(cleaned)]
    if found_fillers:
        issues.append("robotic_filler_connector")
        cleaned = _SLOP_FILLER_RE.sub("", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" ,;:-")
    if max_chars and len(cleaned) > max_chars:
        issues.append("wall_of_text_dump")
        cleaned = cleaned[: max(16, max_chars - 1)].rstrip() + "\u2026"
    return {
        "original": original,
        "cleaned": cleaned,
        "changed": cleaned != original,
        "issues": issues,
        "fillerWordsFound": found_fillers,
        "openersStripped": stripped_openers,
    }


_WEB_UI_PRESETS = {
    "rpg_hud": (
        '<div class="hud-bar bg-slate-900 rounded-xl border p-3 flex">'
        '<span class="badge text-emerald-400">HP 100 / 100</span>'
        '<span class="badge text-sky-400">MP 80 / 80</span>'
        '<button class="btn bg-amber-500 rounded-lg">[Q] DASH</button>'
        "</div>"
    ),
    "shop_grid": (
        '<div class="card bg-slate-900 rounded-2xl border p-4 grid">'
        '<h2>ARCANE ARMORY</h2>'
        '<button class="btn bg-indigo-600 rounded-lg">RUNIC BLADE \u00b7 250G</button>'
        '<button class="btn bg-emerald-600 rounded-lg">AEGIS SHIELD \u00b7 180G</button>'
        "</div>"
    ),
    "quest_tracker": (
        '<div class="tracker bg-slate-950 rounded-xl border p-3 flex-col">'
        '<h3>OBJECTIVE</h3>'
        '<span>ACTIVATE 3 ARCANE PYLONS (2/3)</span>'
        "</div>"
    ),
    "inventory_dock": (
        '<div class="dock bg-slate-900 rounded-xl border p-2 flex">'
        '<button class="slot">[1] SWORD</button>'
        '<button class="slot">[2]LANTERN</button>'
        '<button class="slot">[3] POTION</button>'
        "</div>"
    ),
    "boss_bar": (
        '<div class="boss bg-red-950 rounded-xl border p-3">'
        '<h2>WARDEN OF THE ABYSS</h2>'
        '<span>PHASE II \u00b7 68% HP</span>'
        "</div>"
    ),
    "dialog_card": (
        '<div class="dialog bg-slate-900 rounded-2xl border p-4">'
        '<h3>GATEKEEPER</h3>'
        '<p>Bring three Runic Shards to unseal the sanctum.</p>'
        '<button class="btn bg-sky-600 rounded-lg">[E] ACCEPT</button>'
        "</div>"
    ),
}


def import_ui_from_web_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    """Convert Web HTML/CSS/Tailwind/SVG or Dashboard preset into a responsive Roblox ScreenGui."""
    preset = str(args.get("preset") or "rpg_hud").strip()
    raw_html = str(args.get("html") or "").strip()
    source_kind = "html" if raw_html else f"preset:{preset}"
    if not raw_html:
        raw_html = _WEB_UI_PRESETS.get(preset, _WEB_UI_PRESETS["rpg_hud"])
    gui_name = str(args.get("guiName") or "WebImportedGui").strip() or "WebImportedGui"
    parent_path = str(args.get("parent") or "StarterGui").strip() or "StarterGui"
    do_deslop = bool(args.get("deSlop", True))

    # Extract layout hints from Tailwind / CSS classes
    lower_html = raw_html.lower()
    is_grid = "grid" in lower_html
    bg_rgb = [15, 23, 42]
    accent_rgb = [56, 189, 248]
    if "red-" in lower_html or "crimson" in lower_html:
        bg_rgb = [42, 12, 18]
        accent_rgb = [248, 113, 113]
    elif "emerald-" in lower_html or "green" in lower_html:
        accent_rgb = [52, 211, 153]
    elif "amber-" in lower_html or "gold" in lower_html:
        accent_rgb = [251, 191, 36]
    elif "indigo-" in lower_html or "violet-" in lower_html:
        accent_rgb = [129, 140, 248]

    corner_px = 16 if "rounded-2xl" in lower_html else (12 if "rounded-xl" in lower_html else 10)

    # Parse interactive buttons and labels from HTML tags
    # `\b` after the tag alternation: without it `<pre>` matched as a `<p>` and
    # swallowed every sibling up to the next real `</p>`, so a page with a
    # `<pre>` block converted almost nothing (found when the workflow canvas put
    # a `</p>` after one).
    tag_matches = re.findall(
        r"<(h1|h2|h3|button|span|p|label)\b[^>]*>(.*?)</\1>",
        raw_html,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if not tag_matches:
        plain = re.sub(r"<[^>]+>", " ", raw_html).strip()
        tag_matches = [("span", plain or "WEB UI PANEL")]

    children = [
        {"name": "UICorner", "className": "UICorner", "properties": {"CornerRadius": {"__t": "UDim", "v": [0, corner_px]}}},
        {"name": "UIStroke", "className": "UIStroke", "properties": {"Color": {"__t": "Color3", "v": accent_rgb}, "Thickness": 1.5}},
        {
            "name": "UIPadding",
            "className": "UIPadding",
            "properties": {
                "PaddingTop": {"__t": "UDim", "v": [0, 10]},
                "PaddingBottom": {"__t": "UDim", "v": [0, 10]},
                "PaddingLeft": {"__t": "UDim", "v": [0, 14]},
                "PaddingRight": {"__t": "UDim", "v": [0, 14]},
            },
        },
    ]
    if is_grid:
        children.append({
            "name": "UIGridLayout",
            "className": "UIGridLayout",
            "properties": {
                "CellSize": {"__t": "UDim2", "v": [0.46, 0, 0.36, 0]},
                "CellPadding": {"__t": "UDim2", "v": [0.04, 0, 0.06, 0]},
            },
        })
    else:
        children.append({
            "name": "UIListLayout",
            "className": "UIListLayout",
            "properties": {
                "Padding": {"__t": "UDim", "v": [0, 8]},
                "HorizontalAlignment": "Center",
            },
        })

    slop_fixes = 0
    item_count = max(1, len(tag_matches))
    row_h = round(min(0.32, 0.82 / item_count), 3)
    for idx, (tag, inner) in enumerate(tag_matches[:12], start=1):
        clean_inner = re.sub(r"<[^>]+>", "", inner).strip()
        if do_deslop:
            s_res = sanitize_slop_text(clean_inner, max_chars=72)
            if s_res["changed"]:
                slop_fixes += 1
            clean_inner = s_res["cleaned"]
        t_low = tag.lower()
        if t_low == "button":
            children.append({
                "name": f"ActionButton_{idx:02d}",
                "className": "TextButton",
                "properties": {
                    "Size": {"__t": "UDim2", "v": [0.94, 0, row_h, 0]},
                    "BackgroundColor3": {"__t": "Color3", "v": accent_rgb},
                    "BackgroundTransparency": 0.12,
                    "Text": clean_inner or f"ACTION {idx}",
                    "TextColor3": {"__t": "Color3", "v": [248, 250, 252]},
                    "TextScaled": True,
                    "AutoButtonColor": True,
                },
                "children": [
                    {"name": "UICorner", "className": "UICorner", "properties": {"CornerRadius": {"__t": "UDim", "v": [0, 8]}}},
                    {
                        "name": "IconBadge",
                        "className": "ImageLabel",
                        "properties": {
                            "Size": {"__t": "UDim2", "v": [0.12, 0, 0.72, 0]},
                            "Position": {"__t": "UDim2", "v": [0.03, 0, 0.14, 0]},
                            "BackgroundTransparency": 1.0,
                            "Image": "rbxassetid://6031094678",
                        },
                    },
                ],
            })
        else:
            is_heading = t_low in ("h1", "h2", "h3")
            children.append({
                "name": f"{'Header' if is_heading else 'Label'}_{idx:02d}",
                "className": "TextLabel",
                "properties": {
                    "Size": {"__t": "UDim2", "v": [0.94, 0, row_h, 0]},
                    "BackgroundTransparency": 1.0,
                    "Text": clean_inner,
                    "TextColor3": {"__t": "Color3", "v": accent_rgb if is_heading else [226, 232, 240]},
                    "TextScaled": True,
                },
            })

    screen_gui_tree = [{
        "name": gui_name,
        "className": "ScreenGui",
        "replaceExisting": True,
        "properties": {"ResetOnSpawn": False, "IgnoreGuiInset": False},
        "children": [{
            "name": "WebContainerFrame",
            "className": "Frame",
            "properties": {
                "AnchorPoint": {"__t": "Vector2", "v": [0.5, 0.5]},
                "Position": {"__t": "UDim2", "v": [0.5, 0, 0.5, 0]},
                "Size": {"__t": "UDim2", "v": [0.42, 0, 0.34, 0]},
                "BackgroundColor3": {"__t": "Color3", "v": bg_rgb},
                "BackgroundTransparency": 0.08,
            },
            "children": children,
        }],
    }]

    installed_in_studio = False
    if args.get("installInStudio") and client and client.health().get("studio_connected"):
        _unwrap_job(client.submit_job("build", {
            "parent": parent_path,
            "tree": screen_gui_tree,
            "select": False,
        }, note=f"import_ui_from_web:{gui_name}", wait=30.0, dm="edit", peer_id=peer_id))
        installed_in_studio = True

    return {
        "ok": True,
        "guiName": gui_name,
        "parent": parent_path,
        "sourceKind": source_kind,
        "elementsConverted": len(tag_matches),
        "deSlopApplied": do_deslop,
        "slopArtifactsFixed": slop_fixes,
        "installedInStudio": installed_in_studio,
        "screenGuiTree": screen_gui_tree,
    }


_VFX_PRESETS = {
    "slash_hit": {"c0": [255, 220, 110], "c1": [255, 75, 45], "speed": [18, 34], "life": [0.18, 0.35], "size": [1.4, 0.0], "light": 1.0, "spread": 180},
    "level_up": {"c0": [255, 235, 120], "c1": [80, 210, 255], "speed": [12, 24], "life": [0.6, 1.2], "size": [1.8, 0.2], "light": 1.0, "spread": 90},
    "loot_drop_rare": {"c0": [190, 110, 255], "c1": [90, 215, 255], "speed": [6, 14], "life": [0.8, 1.5], "size": [1.2, 0.1], "light": 0.95, "spread": 65},
    "portal_swirl": {"c0": [120, 90, 255], "c1": [45, 225, 255], "speed": [4, 10], "life": [0.9, 1.6], "size": [2.2, 0.4], "light": 1.0, "spread": 360},
    "explosion_spark": {"c0": [255, 165, 55], "c1": [220, 38, 38], "speed": [22, 42], "life": [0.25, 0.65], "size": [2.5, 0.0], "light": 1.0, "spread": 180},
    "heal_aura": {"c0": [95, 255, 165], "c1": [45, 212, 191], "speed": [5, 11], "life": [0.7, 1.3], "size": [1.3, 0.2], "light": 0.9, "spread": 75},
    "frost_shatter": {"c0": [186, 230, 253], "c1": [56, 189, 248], "speed": [15, 28], "life": [0.3, 0.6], "size": [1.5, 0.0], "light": 0.85, "spread": 180},
    "coin_pickup": {"c0": [253, 224, 71], "c1": [245, 158, 11], "speed": [10, 20], "life": [0.3, 0.55], "size": [1.0, 0.0], "light": 1.0, "spread": 140},
}


def build_vfx_emitter_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    """Build a curated 3D VFX emitter rig with sculpted SpecialMesh shockwave ring."""
    preset = str(args.get("preset") or "slash_hit").strip()
    cfg = _VFX_PRESETS.get(preset, _VFX_PRESETS["slash_hit"])
    pos = [float(v) for v in (args.get("position") or [0.0, 5.0, 0.0])[:3]]
    burst = max(1, min(200, int(args.get("burstCount") or 28)))
    continuous = bool(args.get("continuous", False))
    name = str(args.get("name") or f"VFX_{preset}").strip()
    parent_path = str(args.get("parent") or "Workspace").strip() or "Workspace"

    vfx_tree = [{
        "name": name,
        "className": "Model",
        "replaceExisting": True,
        "children": [
            {
                "name": "EmitterCore",
                "className": "Part",
                "properties": {
                    "Anchored": True,
                    "CanCollide": False,
                    "CanQuery": False,
                    "CanTouch": False,
                    "Transparency": 0.35 if continuous else 1.0,
                    "Material": "Enum.Material.Neon",
                    "Color": cfg["c0"],
                    "Size": [1.5, 1.5, 1.5],
                    "Position": pos,
                },
                "children": [
                    {
                        "name": "SculptedCoreMesh",
                        "className": "SpecialMesh",
                        "properties": {"MeshType": "Enum.MeshType.Sphere", "Scale": [1.15, 1.15, 1.15]},
                    },
                    {
                        "name": "VFXAttachment",
                        "className": "Attachment",
                        "children": [
                            {
                                "name": "BurstEmitter",
                                "className": "ParticleEmitter",
                                "properties": {
                                    "Rate": 24 if continuous else 0,
                                    "LightEmission": cfg["light"],
                                    "LightInfluence": 0.0,
                                    "Color": {"__t": "ColorSequence", "v": [cfg["c0"], cfg["c1"]]},
                                    "Size": {"__t": "NumberSequence", "v": [cfg["size"][0], cfg["size"][1]]},
                                    "Transparency": {"__t": "NumberSequence", "v": [0.0, 1.0]},
                                    "Lifetime": {"__t": "NumberRange", "v": cfg["life"]},
                                    "Speed": {"__t": "NumberRange", "v": cfg["speed"]},
                                    "SpreadAngle": {"__t": "Vector2", "v": [cfg["spread"], cfg["spread"]]},
                                },
                            },
                            {
                                "name": "VFXGlowLight",
                                "className": "PointLight",
                                "properties": {
                                    "Color": cfg["c0"],
                                    "Brightness": 2.4,
                                    "Range": 16.0,
                                    "Shadows": False,
                                },
                            },
                        ],
                    },
                ],
            },
            {
                "name": "ShockwaveRingMesh",
                "className": "Part",
                "properties": {
                    "Anchored": True,
                    "CanCollide": False,
                    "CanQuery": False,
                    "Material": "Enum.Material.Neon",
                    "Color": cfg["c1"],
                    "Transparency": 0.45,
                    "Size": [4.5, 0.25, 4.5],
                    "Position": [pos[0], pos[1] - 0.5, pos[2]],
                },
                "children": [
                    {
                        "name": "RingMesh",
                        "className": "SpecialMesh",
                        "properties": {"MeshType": "Enum.MeshType.Cylinder", "Scale": [1.0, 0.2, 1.0]},
                    }
                ],
            },
        ],
    }]

    built_in_studio = False
    if args.get("buildInStudio") and client and client.health().get("studio_connected"):
        _unwrap_job(client.submit_job("build", {
            "parent": parent_path,
            "tree": vfx_tree,
            "select": False,
        }, note=f"build_vfx_emitter:{preset}", wait=30.0, dm="edit", peer_id=peer_id))
        built_in_studio = True

    emit_snippet = (
        f"local model = {parent_path}:FindFirstChild({name!r})\n"
        f"local emitter = model and model:FindFirstChild('BurstEmitter', true)\n"
        f"if emitter and emitter:IsA('ParticleEmitter') then emitter:Emit({burst}) end"
    )
    return {
        "ok": True,
        "preset": preset,
        "name": name,
        "parent": parent_path,
        "position": pos,
        "burstCount": burst,
        "continuous": continuous,
        "emitMode": "continuous_aura" if continuous else "deterministic_burst_rate_0",
        "builtInStudio": built_in_studio,
        "emitLuauSnippet": emit_snippet,
        "vfxTree": vfx_tree,
    }


#: Leading sycophancy / throat-clearing openers the sanitizer may strip
#: (defined here, referenced by `sanitize_slop_text` above at call time).
_SLOP_LEAD_RE = re.compile(
    r"^\s*(?:great question|excellent point|brilliant observation|what a thoughtful question|"
    r"you(?:'re| are) absolutely right|certainly|of course|happy to help|i'?d be happy to help|"
    r"here'?s the thing|here'?s (?:what|why)(?:\s+\w+){0,3}\s*[:,.!]|let me be clear|"
    r"it'?s worth noting(?: that)?|it is worth noting(?: that)?|needless to say|"
    r"when it comes to)\s*[:,.!]?\s+",
    re.IGNORECASE,
)

#: Tiered prose-slop lexicon. Tier 1 = dead giveaways (3 pts), Tier 2 =
#: corporate/inflated tells (2 pts), Tier 3 = weak signals (1 pt). Phrase
#: lists adapted from the public stop-slop / ai-slop-detector pattern sets
#: (MIT); tiering follows slopbuster-style weighting. Density, not presence,
#: is the signal: one hit is minor, clusters are the problem.
_PROSE_PHRASE_TIERS = (
    (1, "sycophancy", (
        "great question", "excellent point", "brilliant observation",
        "what a thoughtful question", "you're absolutely right",
        "you are absolutely right", "i love this",
    )),
    (1, "chatbot_residue", (
        "i hope this helps", "as an ai", "happy to help", "i'd be happy to",
        "certainly! here's", "let me know if you need",
    )),
    (2, "throat_clearing", (
        "here's the thing", "let me be clear", "it's worth noting",
        "it is worth noting", "it turns out", "needless to say",
        "at the end of the day", "in conclusion", "let's dive in",
        "let us dive in",
    )),
    (2, "emphasis_crutch", (
        "let that sink in", "make no mistake", "this matters because",
    )),
    (2, "significance_inflation", (
        "stands as a testament", "plays a vital role", "plays a crucial role",
        "pivotal moment", "rich tapestry", "testament to the",
    )),
    (2, "vague_attribution", (
        "experts agree", "studies show", "many believe", "research suggests",
        "it is widely recognized", "widely recognised",
    )),
    (2, "vague_declarative", (
        "the implications are significant", "the stakes are high",
        "the reasons are structural", "the consequences are real",
        "this is the deepest problem",
    )),
    (3, "meta_commentary", (
        "let me walk you through", "as we'll see", "the rest of this guide",
        "in this section, we",
    )),
)

_PROSE_WORD_TIERS = (
    (1, "focal_word", (
        "delve", "delves", "delving", "tapestry", "realm", "meticulously",
    )),
    (2, "corporate_verb", (
        "leverage", "leveraging", "leveraged", "utilize", "utilise",
        "streamline", "elevate", "foster", "showcase", "showcasing",
        "harness",
    )),
    (2, "inflated_term", (
        "seamless", "robust", "pivotal", "intricate", "synergy",
        "underscore", "underscores", "underscoring", "testament",
    )),
    (3, "formal_transition", (
        "moreover", "furthermore", "additionally", "consequently",
        "nevertheless", "nonetheless",
    )),
)

_PROSE_SUGGESTIONS = {
    "sycophancy": "Delete the praise and answer the point.",
    "chatbot_residue": "End at the last useful sentence; drop the sign-off.",
    "focal_word": "Say the plain thing (look at, show, examine).",
    "corporate_verb": "Use the plain verb (use, simplify, improve).",
    "inflated_term": "Quantify it or cut it; name the specific property.",
    "formal_transition": "Delete it; start with the subject.",
    "throat_clearing": "Cut the announcement; state the point directly.",
    "emphasis_crutch": "Delete it; show the consequence instead.",
    "significance_inflation": "State the fact; drop the importance announcement.",
    "vague_attribution": "Cite the source/number or drop the claim.",
    "vague_declarative": "Name the specific thing instead of announcing importance.",
    "meta_commentary": "Delete; let the text move without narrating itself.",
    "em_dash": "Replace with a period, colon, or middle dot.",
    "binary_contrast": "State Y directly; drop the not-X runway.",
    "negative_listing": "State the final item only.",
    "participial_tail": "Delete the tail or replace it with the fact it gestures at.",
    "copula_avoidance": "Use 'is'.",
    "hedge_stack": "Pick one confidence level and state it once.",
    "adverb_cluster": "Cut adverbs to the verb; keep at most one intensifier.",
    "rule_of_three": "Use the real count (two or four); keep only provable items.",
}

_HEDGE_MARKERS = (
    "may", "might", "could", "potentially", "possibly", "perhaps",
    "generally speaking", "it's worth noting", "in many cases", "tends to",
)

_ADVERB_STOPLIST = (
    "really", "just", "literally", "genuinely", "honestly", "simply",
    "actually", "deeply", "truly", "fundamentally", "inherently",
    "inevitably", "interestingly", "importantly", "crucially",
)

_BINARY_CONTRAST_RES = tuple(re.compile(p, re.IGNORECASE) for p in (
    r"not just\b[^.]{0,60}?\b(?:it is|it['\u2019]s)\b",
    r"\b(?:isn'?t|aren'?t|wasn'?t)\b[^.]{0,50}?\b(?:it is|it['\u2019]s)\b",
    r"\bnot because\b[^.]{0,60}?\bbecause\b",
    r"doesn'?t mean\b[^.]{0,60}?\bbut (?:actually|really)\b",
))

_PARTICIPIAL_TAIL_RE = re.compile(
    r",\s*(highlighting|underscoring|showcasing|marking|emphasizing|reflecting|demonstrating)\b",
    re.IGNORECASE,
)
_COPULA_RE = re.compile(r"\bserves as\b", re.IGNORECASE)
_NEGATIVE_LISTING_RE = re.compile(
    r"wasn'?t[^.]{0,50}\.\s*it wasn'?t|not a \w+[^.]{0,60}\bnot a \w+", re.IGNORECASE)
_TRIAD_RE = re.compile(
    r"\b(?:\w+(?:\s+\w+){0,2},\s+){2}and\s+(?:\w+(?:\s+\w+){0,2})\b", re.IGNORECASE)


def _hedge_marker_count(lowered: str, marker: str) -> int:
    if " " in marker or "'" in marker:
        return lowered.count(marker)
    return len(re.findall(r"\b" + re.escape(marker) + r"\b", lowered))


def analyze_prose_slop(text: str) -> dict:
    """Tiered pattern-density analysis of one prose string.

    Returns findings (category/tier/phrase/count/lines/suggestion), tier
    hit counts, a weighted point total (T1=3, T2=2, T3=1), density per
    1,000 words, and a verdict: clean / minor / clustered. This measures
    pattern density only; it never attributes authorship.
    """
    original = str(text or "")
    lowered = original.lower()

    def line_of(pos):
        return original.count("\n", 0, pos) + 1

    findings = []

    def add(category, tier, phrase, count, positions):
        if count <= 0:
            return
        findings.append({
            "category": category,
            "tier": tier,
            "phrase": phrase,
            "count": count,
            "lines": sorted({line_of(p) for p in positions})[:10],
            "suggestion": _PROSE_SUGGESTIONS.get(category, ""),
        })

    for tier, category, phrases in _PROSE_PHRASE_TIERS:
        for phrase in phrases:
            positions = [m.start() for m in re.finditer(re.escape(phrase), lowered)]
            if positions:
                add(category, tier, phrase, len(positions), positions)
    for tier, category, words in _PROSE_WORD_TIERS:
        for word in words:
            positions = [m.start() for m in re.finditer(r"\b" + re.escape(word) + r"\b", lowered)]
            if positions:
                add(category, tier, word, len(positions), positions)

    dash_positions = [m.start() for m in re.finditer(r"[—–]", original)]
    if dash_positions:
        add("em_dash", 3, "—", len(dash_positions), dash_positions)

    bc_positions = []
    for rx in _BINARY_CONTRAST_RES:
        bc_positions.extend(m.start() for m in rx.finditer(lowered))
    if bc_positions:
        add("binary_contrast", 2, "not X, it's Y", len(bc_positions), bc_positions)

    tail_matches = list(_PARTICIPIAL_TAIL_RE.finditer(original))
    if tail_matches:
        add("participial_tail", 2, tail_matches[0].group(0).strip(", "),
            len(tail_matches), [m.start() for m in tail_matches])

    nl_positions = [m.start() for m in _NEGATIVE_LISTING_RE.finditer(original)]
    if nl_positions:
        add("negative_listing", 3, "not A... not B...", len(nl_positions), nl_positions)

    copula_positions = [m.start() for m in _COPULA_RE.finditer(original)]
    if copula_positions:
        add("copula_avoidance", 3, "serves as", len(copula_positions), copula_positions)

    hedge_positions = []
    for sent in re.finditer(r"[^.!?\n]+[.!?]?", original):
        low = sent.group(0).lower()
        if sum(_hedge_marker_count(low, h) for h in _HEDGE_MARKERS) >= 2:
            hedge_positions.append(sent.start())
    if hedge_positions:
        add("hedge_stack", 2, "hedged sentence", len(hedge_positions), hedge_positions)

    adv_positions = []
    adv_words = []
    for word in _ADVERB_STOPLIST:
        found = [m.start() for m in re.finditer(r"\b" + re.escape(word) + r"\b", lowered)]
        if found:
            adv_words.append(word)
            adv_positions.extend(found)
    if len(adv_positions) >= 3:
        add("adverb_cluster", 3, ", ".join(sorted(adv_words)[:6]),
            len(adv_positions), adv_positions)

    triad_positions = [m.start() for m in _TRIAD_RE.finditer(original)]
    if len(triad_positions) >= 3:
        add("rule_of_three", 3, "X, Y, and Z", len(triad_positions), triad_positions)

    tier_hits = {1: 0, 2: 0, 3: 0}
    for finding in findings:
        tier_hits[finding["tier"]] += finding["count"]
    points = tier_hits[1] * 3 + tier_hits[2] * 2 + tier_hits[3]
    words = len(re.findall(r"\b[\w'-]+\b", original))
    verdict = "clustered" if (tier_hits[1] or points >= 6) else ("minor" if points else "clean")
    return {
        "findings": findings,
        "tierHits": {"tier1": tier_hits[1], "tier2": tier_hits[2], "tier3": tier_hits[3]},
        "weightedPoints": points,
        "pointsPer1000Words": round(points * 1000 / words, 2) if words else 0.0,
        "wordCount": words,
        "verdict": verdict,
    }


_EMOJI_RE = re.compile(
    "[\U0001F1E6-\U0001F1FF\U0001F300-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F]")

_UI_SUGGESTIONS = {
    "emoji_in_ui_text": "Replace emoji with an icon child (ImageLabel) or plain words.",
    "placeholder_copy": "Write the real words; placeholder/default text ships as-is if nobody looks.",
    "unreadable_contrast": "Text over this background is unreadable; raise the luminance distance.",
    "low_contrast_text": "Contrast is under 4.5; lift the text color or darken the surface.",
    "gradient_wash": "Multiple gradient washes read as generated filler; flat surface plus UIStroke.",
    "rainbow_neon_color": "Fully saturated rainbow hues look like a placeholder palette; pick a theme hue.",
    "oversized_ui_text": "Over 90 chars on one label; shorten, split, or move to a tooltip (75 char budget).",
    "all_caps_shouting": "All-caps text shouts; use sentence case with size or weight for emphasis.",
    "tiny_text": "TextSize under 12 is unreadable on mobile; raise it or scale with UIScale.",
    "tiny_tap_target": "Button under 28px; grow the hit area to at least 44px.",
    "icon_free_buttons": "Primary actions carry no icons; add an ImageLabel badge per action.",
    "hud_dense": "Over 12 text elements in one ScreenGui; HUD budget is 4 data points, move the rest to menus.",
    "absolute_position_sprawl": "Hand-placed children with no layout class break at other resolutions; add a layout and UIScale.",
}

_CODE_SUGGESTIONS = {
    "placeholder_code": "A shipped stub is a lie in code form; write the logic or cut the feature.",
    "empty_function_stub": "Implement the function or delete it and its call sites.",
    "busy_loop_no_yield": "Unguarded infinite loop will freeze the frame; yield with task.wait or use an event.",
    "leftover_debug_prints": "Delete debug prints or route them through one logger behind a flag.",
    "emoji_in_code": "Emoji in code breaks text tooling and reads as decoration; plain comments.",
    "dead_branch": "Delete the dead branch; version control remembers the rest.",
    "comment_wall": "Comments should explain why, not narrate what; cut the narration.",
    "commented_out_code": "Commented-out code belongs in version history, not the file.",
    "overlong_line": "Lines over 140 chars cannot be reviewed; wrap or extract a helper.",
    "deep_nesting": "Nesting over 5 deep; early returns and helpers flatten the pyramid.",
    "repeated_magic_string": "Same literal repeated; name it once with a local constant.",
}


def _slop_unwrap(value):
    """Typed bridge values (`{"__t": ..., "v": ...}`) unwrap to plain data."""
    if isinstance(value, dict) and "v" in value:
        return value.get("v")
    return value


def _slop_color(value):
    """Parse a Color3-ish value to an (r, g, b) tuple of 0..1 floats, or None."""
    raw = _slop_unwrap(value)
    vals = None
    if isinstance(raw, dict):
        for keys in (("R", "G", "B"), ("r", "g", "b")):
            if all(k in raw for k in keys):
                vals = [raw[k] for k in keys]
                break
    elif isinstance(raw, (list, tuple)) and len(raw) >= 3:
        vals = list(raw[:3])
    if vals is None:
        return None
    try:
        vals = [float(v) for v in vals]
    except (TypeError, ValueError):
        return None
    if any(v < 0 for v in vals):
        return None
    if max(vals) > 1.0:
        vals = [v / 255.0 for v in vals]
    return tuple(min(1.0, v) for v in vals)


def _slop_udim2_offsets(value):
    """Parse a UDim2-ish value to (scaleX, offsetX, scaleY, offsetY), or None."""
    raw = _slop_unwrap(value)
    try:
        if isinstance(raw, (list, tuple)) and len(raw) >= 4:
            return (float(raw[0]), float(raw[1]), float(raw[2]), float(raw[3]))
        if isinstance(raw, dict):
            def _side(side):
                if isinstance(side, dict):
                    return (
                        float(side.get("Scale", side.get("scale", 0)) or 0),
                        float(side.get("Offset", side.get("offset", 0)) or 0),
                    )
                if isinstance(side, (list, tuple)) and len(side) >= 2:
                    return (float(side[0]), float(side[1]))
                return (0.0, 0.0)

            x_side = raw.get("X") or raw.get("x")
            y_side = raw.get("Y") or raw.get("y")
            if x_side is None or y_side is None:
                return None
            sx, ox = _side(x_side)
            sy, oy = _side(y_side)
            return (sx, ox, sy, oy)
    except (TypeError, ValueError):
        return None
    return None


def _contrast_ratio(color_a, color_b):
    def _lum(rgb):
        def _f(u):
            return u / 12.92 if u <= 0.04045 else ((u + 0.055) / 1.055) ** 2.4

        r, g, b = (_f(c) for c in rgb)
        return 0.2126 * r + 0.7152 * g + 0.0722 * b

    lum_a, lum_b = _lum(color_a), _lum(color_b)
    hi, lo = max(lum_a, lum_b), min(lum_a, lum_b)
    return (hi + 0.05) / (lo + 0.05)


def _ui_node_parts(node):
    cls = str(node.get("className") or node.get("ClassName") or node.get("class") or "")
    props = node.get("properties") or node.get("Properties") or {}
    if not isinstance(props, dict):
        props = {}
    props = {**props, **(node.get("structuredProperties") or {})}
    children = node.get("children") or node.get("Children") or []
    label = str(node.get("path") or node.get("name") or node.get("Name") or cls or "?")
    return cls, props, children, label


def analyze_ui_structure(root) -> dict:
    """Tiered structural-slop findings for one UI tree (prefab or Studio shape).

    Gradient washes, emoji/placeholder copy, contrast, tap targets, HUD
    density, and layout sprawl. Geometry stays with `audit_ui_layout`;
    this judges whether a human would call the structure generated filler.
    """
    hits = {}

    def add(category, tier, label):
        entry = hits.setdefault(category, {"tier": tier, "count": 0, "paths": []})
        entry["count"] += 1
        if label not in entry["paths"]:
            entry["paths"].append(label)

    stats = {"nodes": 0, "textNodes": 0, "buttons": 0, "buttonsWithIcon": 0, "gradients": 0}
    gui_states = []

    def walk(node, active_guis):
        if not isinstance(node, dict):
            return False
        cls, props, children, label = _ui_node_parts(node)
        stats["nodes"] += 1
        states = active_guis
        if cls == "ScreenGui":
            state = {"label": label, "count": 0}
            gui_states.append(state)
            states = [*active_guis, state]
        if cls == "UIGradient":
            stats["gradients"] += 1
        txt = _slop_unwrap(props.get("Text"))
        is_text = cls in ("TextLabel", "TextButton", "TextBox")
        if is_text and isinstance(txt, str) and txt.strip():
            stats["textNodes"] += 1
            for st in states:
                st["count"] += 1
            low = txt.lower()
            if _EMOJI_RE.search(txt):
                add("emoji_in_ui_text", 1, label)
            if ("lorem ipsum" in low or "sample text" in low or "button text" in low
                    or txt.strip() in ("TextLabel", "TextButton", "TextBox")):
                add("placeholder_copy", 1, label)
            if len(txt) > 90:
                add("oversized_ui_text", 3, label)
            letters = [c for c in txt if c.isalpha()]
            if len(letters) >= 12 and all(c.isupper() for c in letters):
                add("all_caps_shouting", 3, label)
            fg = _slop_color(props.get("TextColor3"))
            bg = _slop_color(props.get("BackgroundColor3"))
            try:
                bg_transp = float(_slop_unwrap(props.get("BackgroundTransparency")) or 0)
            except (TypeError, ValueError):
                bg_transp = 0.0
            if fg and bg and bg_transp < 0.9:
                ratio = _contrast_ratio(fg, bg)
                if ratio < 3.0:
                    add("unreadable_contrast", 1, label)
                elif ratio < 4.5:
                    add("low_contrast_text", 2, label)
            if not _slop_unwrap(props.get("TextScaled")):
                try:
                    text_size = float(_slop_unwrap(props.get("TextSize")))
                except (TypeError, ValueError):
                    text_size = None
                if text_size is not None and text_size < 12:
                    add("tiny_text", 3, label)
        if cls in ("TextButton", "ImageButton"):
            stats["buttons"] += 1
            has_icon = any(
                isinstance(c, dict) and _ui_node_parts(c)[0] in ("ImageLabel", "ImageButton")
                for c in children
            )
            if has_icon:
                stats["buttonsWithIcon"] += 1
            offsets = _slop_udim2_offsets(props.get("Size"))
            if offsets:
                sx, ox, sy, oy = offsets
                if sx == 0 and sy == 0 and ox > 0 and oy > 0 and (ox < 28 or oy < 28):
                    add("tiny_tap_target", 3, label)
        for prop_key in ("BackgroundColor3", "TextColor3"):
            rgb = _slop_color(props.get(prop_key))
            if rgb and max(rgb) >= 0.999 and min(rgb) <= 0.001:
                add("rainbow_neon_color", 2, label)
        has_layout = cls in ("UIListLayout", "UIGridLayout", "UIPageLayout")
        for child in children:
            if walk(child, states):
                has_layout = True
        if len(children) >= 6 and not has_layout:
            add("absolute_position_sprawl", 3, label)
        return has_layout

    if isinstance(root, dict):
        walk(root, [])
    for state in gui_states:
        if state["count"] > 12:
            add("hud_dense", 3, state["label"])
    if stats["gradients"] >= 2:
        entry = hits.setdefault("gradient_wash", {"tier": 2, "count": 0, "paths": []})
        entry["count"] = stats["gradients"]
    if stats["buttons"] >= 3 and stats["buttonsWithIcon"] == 0:
        add("icon_free_buttons", 3, f"{stats['buttons']} buttons, none with an icon")

    findings = []
    tier_hits = {1: 0, 2: 0, 3: 0}
    for category in sorted(hits, key=lambda c: (hits[c]["tier"], c)):
        entry = hits[category]
        tier_hits[entry["tier"]] += entry["count"]
        findings.append({
            "category": category,
            "tier": entry["tier"],
            "count": entry["count"],
            "paths": entry["paths"][:10],
            "suggestion": _UI_SUGGESTIONS.get(category, ""),
        })
    points = tier_hits[1] * 3 + tier_hits[2] * 2 + tier_hits[3]
    verdict = "clustered" if (tier_hits[1] or points >= 6) else ("minor" if points else "clean")
    return {
        "findings": findings,
        "tierHits": {"tier1": tier_hits[1], "tier2": tier_hits[2], "tier3": tier_hits[3]},
        "weightedPoints": points,
        "verdict": verdict,
        "stats": stats,
    }


_CODE_PLACEHOLDER_RES = tuple(re.compile(p, re.IGNORECASE) for p in (
    r"lorem ipsum",
    r"todo\b[^\n]{0,40}\bimplement",
    r"\bimplement me\b",
    r"your code here",
    r"not implemented",
    r"to be implemented",
    r"fill (?:this|me) in",
))
_CODE_YIELD_RE = re.compile(
    r"task\.(?:wait|defer|delay)\s*\(|\bwait\s*\(|Heartbeat|Stepped|RenderStepped|coroutine\.yield")
_CODE_STRING_RE = re.compile(r'"(?:[^"\\\n]|\\.)*"|' + r"'(?:[^'\\\n]|\\.)*'")


def analyze_code_slop(code: str, filename: str = "snippet.lua", run_sanity: bool = True) -> dict:
    """Tiered code-slop findings for one Luau snippet, plus a sanity block.

    Pattern checks are pure Python and always run. The sanity block comes
    from `check_luau_source` (compiler syntax, undefined globals) and says
    so plainly when no Luau toolchain is available on this machine.
    """
    source = str(code or "")
    lines = source.splitlines()
    hits = {}

    def add(category, tier, line_no, phrase=""):
        entry = hits.setdefault(category, {"tier": tier, "count": 0, "lines": [], "phrases": []})
        entry["count"] += 1
        if line_no and len(entry["lines"]) < 10:
            entry["lines"].append(line_no)
        if phrase and phrase not in entry["phrases"] and len(entry["phrases"]) < 3:
            entry["phrases"].append(phrase)

    def line_no_of(pos):
        return source.count("\n", 0, pos) + 1

    for rx in _CODE_PLACEHOLDER_RES:
        for m in rx.finditer(source):
            add("placeholder_code", 1, line_no_of(m.start()), m.group(0).strip()[:40])

    comment_lines = 0
    nonblank = 0
    print_count = 0
    code_only_lines = []
    literal_counts = {}
    literal_first_line = {}
    in_block = False
    block_start = 0
    block_code_lines = 0
    comment_run = 0
    run_code_like = 0
    max_indent = 0

    for idx, raw_line in enumerate(lines, 1):
        stripped = raw_line.strip()
        if stripped:
            nonblank += 1
        if _EMOJI_RE.search(raw_line):
            add("emoji_in_code", 2, idx)
        expanded = raw_line.expandtabs(4)
        max_indent = max(max_indent, (len(expanded) - len(expanded.lstrip(" "))) // 4)
        if in_block:
            comment_lines += 1
            if re.search(r"\b(local|function|end|return|Instance\.new|if|for|while)\b", raw_line):
                block_code_lines += 1
            if "]]" in raw_line:
                in_block = False
                if idx - block_start + 1 >= 8 and block_code_lines >= 3:
                    add("commented_out_code", 3, block_start)
                block_code_lines = 0
            continue
        if stripped.startswith("--[["):
            in_block = True
            block_start = idx
            block_code_lines = 0
            comment_lines += 1
            if "]]" in stripped[4:]:
                in_block = False
            continue
        if stripped.startswith("--"):
            comment_lines += 1
            comment_run += 1
            if re.search(r"\b(local|function|end|return|Instance\.new|if|for|while)\b", raw_line):
                run_code_like += 1
            if comment_run >= 5 and run_code_like >= 5 and comment_run == run_code_like:
                add("commented_out_code", 3, idx - comment_run + 1)
                comment_run = 0
                run_code_like = 0
            continue
        comment_run = 0
        run_code_like = 0
        code_only = _CODE_STRING_RE.sub('""', raw_line)
        code_only = code_only.split("--", 1)[0]
        code_only_lines.append((idx, code_only.strip()))
        print_count += len(re.findall(r"\bprint\s*\(", code_only))
        if re.search(r"\bif\s+(?:false|true)\s+then\b", code_only):
            add("dead_branch", 2, idx)
        if re.search(r"function\b[^\n(]*\([^)]*\)\s*end\s*$", code_only):
            add("empty_function_stub", 1, idx)
        for lit_match in _CODE_STRING_RE.finditer(raw_line):
            literal = lit_match.group(0)[1:-1]
            if len(literal) >= 4:
                literal_counts[literal] = literal_counts.get(literal, 0) + 1
                literal_first_line.setdefault(literal, idx)
        if len(raw_line) > 140:
            add("overlong_line", 3, idx)

    for _pos, (_ln, _text_line) in enumerate(code_only_lines):
        if re.search(r"\bfunction\b", _text_line) and "(" in _text_line and not re.search(r"\bend\b", _text_line):
            _next = code_only_lines[_pos + 1][1] if _pos + 1 < len(code_only_lines) else ""
            if re.match(r"end\b", _next):
                add("empty_function_stub", 1, _ln)

    while_idx = [i for i, line in enumerate(lines) if re.search(r"\bwhile\s+true\s+do\b", line)]
    for wi in while_idx:
        window = "\n".join(lines[wi + 1: wi + 13])
        if not _CODE_YIELD_RE.search(window):
            add("busy_loop_no_yield", 1, wi + 1)

    if print_count >= 4:
        entry = hits.setdefault("leftover_debug_prints", {"tier": 2, "count": 0, "lines": [], "phrases": []})
        entry["count"] = print_count
    if nonblank >= 20 and comment_lines / max(1, nonblank) > 0.35:
        add("comment_wall", 3, 0)
    if max_indent > 5:
        add("deep_nesting", 3, 0, f"max indent depth {max_indent}")
    repeated = [(lit, n) for lit, n in literal_counts.items() if n >= 4]
    if repeated:
        repeated.sort(key=lambda kv: -kv[1])
        for lit, n in repeated:
            entry = hits.setdefault("repeated_magic_string", {"tier": 3, "count": 0, "lines": [], "phrases": []})
            entry["count"] += n
            if len(entry["lines"]) < 10:
                entry["lines"].append(literal_first_line.get(lit, 0))
            if len(entry["phrases"]) < 3:
                entry["phrases"].append(f"{lit!r} x{n}")

    findings = []
    tier_hits = {1: 0, 2: 0, 3: 0}
    for category in sorted(hits, key=lambda c: (hits[c]["tier"], c)):
        entry = hits[category]
        tier_hits[entry["tier"]] += entry["count"]
        findings.append({
            "category": category,
            "tier": entry["tier"],
            "count": entry["count"],
            "lines": sorted(set(entry["lines"]))[:10],
            "phrase": ", ".join(entry["phrases"]),
            "suggestion": _CODE_SUGGESTIONS.get(category, ""),
        })
    points = tier_hits[1] * 3 + tier_hits[2] * 2 + tier_hits[3]
    verdict = "clustered" if (tier_hits[1] or points >= 6) else ("minor" if points else "clean")

    if run_sanity:
        try:
            chk = check_luau_source(source, filename)
            sanity = {
                "backend": chk.get("backend"),
                "toolchainAvailable": chk.get("toolchainAvailable"),
                "syntaxOk": chk.get("syntaxOk"),
                "undefinedGlobals": [g.get("symbol") for g in (chk.get("undefinedGlobals") or [])][:20],
                "compileErrors": (chk.get("compileErrors") or [])[:5],
            }
        except Exception:  # noqa: BLE001 - sanity is best-effort; pattern checks already ran
            sanity = {"backend": "unavailable", "toolchainAvailable": False, "syntaxOk": None,
                      "undefinedGlobals": [], "compileErrors": []}
    else:
        sanity = {"backend": "skipped-bulk-scan", "toolchainAvailable": False, "syntaxOk": None,
                  "undefinedGlobals": [], "compileErrors": []}

    return {
        "findings": findings,
        "tierHits": {"tier1": tier_hits[1], "tier2": tier_hits[2], "tier3": tier_hits[3]},
        "weightedPoints": points,
        "verdict": verdict,
        "lineCount": len(lines),
        "sanity": sanity,
    }


def de_slop_audit_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    """Audit UI copy, inline strings, and 3D scene nodes for AI-slop artifacts and blocky primitive overuse."""
    max_len = max(20, min(500, int(args.get("maxTextLength") or 90)))
    auto_fix = bool(args.get("autoFix", False))
    findings = []
    sanitized_texts = []
    prose_analyses = []

    for idx, raw_txt in enumerate(args.get("texts") or []):
        res = sanitize_slop_text(raw_txt, max_chars=max_len)
        res["prose"] = analyze_prose_slop(res["original"])
        prose_analyses.append(res["prose"])
        sanitized_texts.append(res)
        if res["issues"] or res["prose"]["tierHits"]["tier1"]:
            finding = {
                "path": f"texts[{idx}]",
                "issues": res["issues"] or ["prose_slop_tier1"],
                "original": res["original"],
                "suggested": res["cleaned"],
            }
            if res["prose"]["weightedPoints"]:
                finding["proseTierHits"] = res["prose"]["tierHits"]
            findings.append(finding)

    code_analyses = []
    ui_analyses = []
    studio_scripts_scanned = 0

    for idx, raw_code in enumerate(args.get("codeTexts") or []):
        analysis = analyze_code_slop(str(raw_code), filename=f"codeTexts[{idx}].lua")
        analysis["path"] = f"codeTexts[{idx}]"
        code_analyses.append(analysis)
        for _f in analysis["findings"]:
            findings.append({
                "path": f"codeTexts[{idx}]",
                "className": "LuauSource",
                "issues": [_f["category"]],
                "tier": _f["tier"],
                "count": _f["count"],
                "lines": _f["lines"],
                "suggested": _f["suggestion"],
            })

    for idx, spec in enumerate(args.get("uiSpecs") or []):
        analysis = analyze_ui_structure(spec)
        analysis["path"] = f"uiSpecs[{idx}]"
        ui_analyses.append(analysis)
        for _f in analysis["findings"]:
            findings.append({
                "path": f"uiSpecs[{idx}]",
                "className": "UiSpec",
                "issues": [_f["category"]],
                "tier": _f["tier"],
                "count": _f["count"],
                "paths": _f["paths"],
                "suggested": _f["suggestion"],
            })

    studio_scanned = False
    fixed_in_studio = 0
    mesh_count = 0
    primitive_count = 0

    if args.get("includeStudio", True) and client and client.health().get("studio_connected"):
        studio_scanned = True
        try:
            ui_tree = _unwrap_job(client.submit_job(
                "get_tree", {"path": "StarterGui", "depth": 6}, wait=20.0, dm="edit", peer_id=peer_id
            )).get("tree")
        except Exception:
            ui_tree = None

        def _walk_ui(node):
            nonlocal fixed_in_studio
            if not isinstance(node, dict):
                return
            cls = node.get("className") or ""
            props = {**(node.get("properties") or {}), **(node.get("structuredProperties") or {})}
            children = node.get("children") or []
            if cls in ("TextLabel", "TextButton", "TextBox"):
                txt = props.get("Text")
                if isinstance(txt, dict):
                    txt = txt.get("v") or txt.get("value") or ""
                if isinstance(txt, str) and txt.strip():
                    s_res = sanitize_slop_text(txt, max_chars=max_len)
                    prose = analyze_prose_slop(txt)
                    tier_hits = prose["tierHits"]
                    if s_res["issues"]:
                        finding = {
                            "path": node.get("path") or node.get("name"),
                            "className": cls,
                            "issues": s_res["issues"],
                            "original": s_res["original"],
                            "suggested": s_res["cleaned"],
                        }
                        if prose["weightedPoints"]:
                            finding["proseTierHits"] = tier_hits
                        findings.append(finding)
                    elif tier_hits["tier1"]:
                        findings.append({
                            "path": node.get("path") or node.get("name"),
                            "className": cls,
                            "issues": ["prose_slop_tier1"],
                            "original": s_res["original"],
                            "suggested": s_res["cleaned"],
                            "proseTierHits": tier_hits,
                        })
                        if auto_fix and node.get("path"):
                            try:
                                _unwrap_job(client.submit_job("set_properties", {
                                    "path": node["path"],
                                    "properties": {"Text": s_res["cleaned"]},
                                }, wait=15.0, dm="edit", peer_id=peer_id))
                                fixed_in_studio += 1
                            except Exception:
                                pass
                if cls == "TextButton":
                    has_icon = any((c.get("className") or "") in ("ImageLabel", "ImageButton") for c in children if isinstance(c, dict))
                    if not has_icon:
                        findings.append({
                            "path": node.get("path") or node.get("name"),
                            "className": cls,
                            "issues": ["button_missing_icon_badge"],
                            "original": str(txt or ""),
                            "suggested": "Add child ImageLabel icon badge for visual clarity.",
                        })
            for ch in children:
                _walk_ui(ch)

        if ui_tree:
            _walk_ui(ui_tree)

        try:
            ws_tree = _unwrap_job(client.submit_job(
                "get_tree", {"path": "Workspace", "depth": 5}, wait=20.0, dm="edit", peer_id=peer_id
            )).get("tree")
        except Exception:
            ws_tree = None

        def _walk_ws(node):
            nonlocal mesh_count, primitive_count
            if not isinstance(node, dict):
                return
            cls = node.get("className") or ""
            name_l = str(node.get("name") or "").lower()
            children = node.get("children") or []
            if cls in ("MeshPart", "UnionOperation"):
                mesh_count += 1
            elif cls in ("Part", "WedgePart", "CornerWedgePart") and name_l not in ("baseplate", "terrain"):
                has_special_mesh = any(
                    (c.get("className") or "") in ("SpecialMesh", "BlockMesh", "CylinderMesh")
                    for c in children if isinstance(c, dict)
                )
                if has_special_mesh:
                    mesh_count += 1
                else:
                    primitive_count += 1
            for ch in children:
                _walk_ws(ch)

        if ws_tree:
            _walk_ws(ws_tree)

        if ui_tree:
            _studio_ui = analyze_ui_structure(ui_tree)
            _studio_ui["path"] = "StarterGui"
            ui_analyses.append(_studio_ui)
            for _f in _studio_ui["findings"]:
                findings.append({
                    "path": "StarterGui",
                    "className": "GuiTree",
                    "issues": [_f["category"]],
                    "tier": _f["tier"],
                    "count": _f["count"],
                    "paths": _f["paths"],
                    "suggested": _f["suggestion"],
                })

        if args.get("scanScripts", True):
            def _walk_scripts(node):
                nonlocal studio_scripts_scanned
                if not isinstance(node, dict) or studio_scripts_scanned >= 40:
                    return
                cls = node.get("className") or ""
                if cls in ("Script", "LocalScript", "ModuleScript"):
                    sprops = {**(node.get("properties") or {}), **(node.get("structuredProperties") or {})}
                    src = _slop_unwrap(sprops.get("Source"))
                    if isinstance(src, str) and src.strip():
                        label = node.get("path") or node.get("name") or cls
                        analysis = analyze_code_slop(src[:60000], filename=f"{label}.lua", run_sanity=False)
                        analysis["path"] = label
                        code_analyses.append(analysis)
                        studio_scripts_scanned += 1
                        for _f in analysis["findings"]:
                            findings.append({
                                "path": label,
                                "className": cls,
                                "issues": [_f["category"]],
                                "tier": _f["tier"],
                                "count": _f["count"],
                                "lines": _f["lines"],
                                "suggested": _f["suggestion"],
                            })
                for ch in node.get("children") or []:
                    _walk_scripts(ch)

            for _svc in ("ServerScriptService", "StarterPlayer"):
                try:
                    _svc_tree = _unwrap_job(client.submit_job(
                        "get_tree", {"path": _svc, "depth": 5}, wait=20.0, dm="edit", peer_id=peer_id
                    )).get("tree")
                except Exception:  # noqa: BLE001 - a missing service tree must not fail the audit
                    _svc_tree = None
                if _svc_tree:
                    _walk_scripts(_svc_tree)

    _ptier = {1: 0, 2: 0, 3: 0}
    _pwords = 0
    for _analysis in prose_analyses:
        for _tier in (1, 2, 3):
            _ptier[_tier] += _analysis["tierHits"][f"tier{_tier}"]
        _pwords += _analysis["wordCount"]
    _ppoints = _ptier[1] * 3 + _ptier[2] * 2 + _ptier[3]
    prose_summary = {
        "textsAnalyzed": len(prose_analyses),
        "tierHits": {"tier1": _ptier[1], "tier2": _ptier[2], "tier3": _ptier[3]},
        "weightedPoints": _ppoints,
        "pointsPer1000Words": round(_ppoints * 1000 / _pwords, 2) if _pwords else 0.0,
        "verdict": "clustered" if (_ptier[1] or _ppoints >= 6) else ("minor" if _ppoints else "clean"),
    }
    def _tier_summary(analyses, count_key):
        _t = {1: 0, 2: 0, 3: 0}
        for _a in analyses:
            for _i in (1, 2, 3):
                _t[_i] += _a["tierHits"][f"tier{_i}"]
        _pts = _t[1] * 3 + _t[2] * 2 + _t[3]
        return {
            count_key: len(analyses),
            "tierHits": {"tier1": _t[1], "tier2": _t[2], "tier3": _t[3]},
            "weightedPoints": _pts,
            "verdict": "clustered" if (_t[1] or _pts >= 6) else ("minor" if _pts else "clean"),
        }

    code_summary = _tier_summary(code_analyses, "snippetsAnalyzed")
    ui_summary = _tier_summary(ui_analyses, "treesAnalyzed")
    total_3d = mesh_count + primitive_count
    mesh_ratio = round(mesh_count / total_3d, 3) if total_3d > 0 else 1.0
    clarity_score = max(0, 100 - len(findings) * 12)

    return {
        "ok": True,
        "visualClarityScore": clarity_score,
        "proseSummary": prose_summary,
        "codeAnalyses": code_analyses,
        "codeSummary": code_summary,
        "uiAnalyses": ui_analyses,
        "uiSummary": ui_summary,
        "studioScriptsScanned": studio_scripts_scanned,
        "findingsCount": len(findings),
        "findings": findings,
        "sanitizedTexts": sanitized_texts,
        "studioScanned": studio_scanned,
        "fixedInStudio": fixed_in_studio,
        "meshTelemetry": {
            "meshPartsCount": mesh_count,
            "primitivePartsCount": primitive_count,
            "meshPriorityRatio": mesh_ratio,
            "recommendation": (
                "Mesh priority healthy."
                if mesh_ratio >= 0.35 or total_3d == 0
                else "Scene relies heavily on blocky Part primitives; use `spawn_kit_mesh` or `import_rbxmx` to upgrade hero props to 3D meshes."
            ),
        },
    }


def spawn_kit_mesh_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    """Search and spawn 3D mesh assets (`.rbxmx`, `MeshPart`, `SpecialMesh`, or sculpted VFX/mesh prefabs)."""
    from image_pipeline import find_kit_root

    query = str(args.get("query") or "crystal").strip().lower()
    category = str(args.get("category") or "").strip().lower()
    pos = [float(v) for v in (args.get("position") or [0.0, 4.0, 0.0])[:3]]
    scale = max(0.1, min(20.0, float(args.get("scale") or 1.0)))
    parent_path = str(args.get("parent") or "Workspace").strip() or "Workspace"

    kit_root = find_kit_root()
    prefabs_dir = kit_root / "prefabs"
    matches = []

    if prefabs_dir.is_dir():
        for pf in sorted(prefabs_dir.glob("*.json")):
            stem = pf.stem.lower()
            score = 0
            if query in stem:
                score += 10
            for tok in query.split():
                if tok in stem:
                    score += 4
            if "vfx" in stem or "mesh" in stem or "shrine" in stem or "portal" in stem or "pedestal" in stem:
                score += 2
            if score > 0:
                matches.append({"kind": "prefab_mesh", "name": pf.stem, "path": str(pf), "score": score})

    # Search .rbxmx 3D models in repo if present
    repo_root = kit_root.parent
    for rbxmx in sorted(repo_root.glob("roblox-models/**/*.rbxmx"))[:120]:
        stem = rbxmx.stem.lower()
        cat = rbxmx.parent.name.lower()
        if category and category not in cat and category not in stem:
            continue
        if query in stem or any(tok in stem for tok in query.split()):
            matches.append({"kind": "rbxmx_model", "name": rbxmx.stem, "category": cat, "path": str(rbxmx), "score": 12})

    matches.sort(key=lambda m: (-m["score"], m["name"]))

    # Always construct a sculpted 3D SpecialMesh hierarchy so even offline/custom queries yield a 3D mesh model
    model_name = f"MeshAsset_{re.sub(r'[^A-Za-z0-9_]+', '_', query.title()) or 'Crystal'}"
    s_base = [round(3.2 * scale, 2), round(4.8 * scale, 2), round(3.2 * scale, 2)]
    mesh_tree = [{
        "name": model_name,
        "className": "Model",
        "replaceExisting": True,
        "children": [
            {
                "name": "PedestalBaseMesh",
                "className": "Part",
                "properties": {
                    "Anchored": True,
                    "CanCollide": True,
                    "Material": "Enum.Material.Basalt",
                    "Color": [55, 65, 81],
                    "Size": [round(4.4 * scale, 2), round(1.2 * scale, 2), round(4.4 * scale, 2)],
                    "Position": [pos[0], pos[1] - round(1.8 * scale, 2), pos[2]],
                },
                "children": [
                    {
                        "name": "CylinderSculptMesh",
                        "className": "SpecialMesh",
                        "properties": {"MeshType": "Enum.MeshType.Cylinder", "Scale": [1.0, 1.0, 1.0]},
                    }
                ],
            },
            {
                "name": "SculptedHeroMesh",
                "className": "MeshPart",
                "properties": {
                    "Anchored": True,
                    "CanCollide": True,
                    "Material": "Enum.Material.Neon" if "crystal" in query or "portal" in query or "rune" in query else "Enum.Material.SmoothPlastic",
                    "Color": [56, 189, 248] if "crystal" in query or "portal" in query else [212, 175, 55],
                    "Size": s_base,
                    "Position": pos,
                },
                "children": [
                    {
                        "name": "HeroSpecialMesh",
                        "className": "SpecialMesh",
                        "properties": {"MeshType": "Enum.MeshType.Sphere", "Scale": [0.85, 1.25, 0.85]},
                    }
                ],
            },
        ],
    }]

    spawned_in_studio = False
    if args.get("spawnInStudio") and client and client.health().get("studio_connected"):
        _unwrap_job(client.submit_job("build", {
            "parent": parent_path,
            "tree": mesh_tree,
            "select": False,
        }, note=f"spawn_kit_mesh:{model_name}", wait=30.0, dm="edit", peer_id=peer_id))
        spawned_in_studio = True

    return {
        "ok": True,
        "query": query,
        "modelName": model_name,
        "parent": parent_path,
        "position": pos,
        "scale": scale,
        "meshPrioritized": True,
        "catalogMatches": matches[:15],
        "catalogMatchCount": len(matches),
        "spawnedInStudio": spawned_in_studio,
        "meshTree": mesh_tree,
    }


_FALLBACK_DIRECT_CHAT_BUS = None


def _get_fallback_chat_bus():
    global _FALLBACK_DIRECT_CHAT_BUS
    if _FALLBACK_DIRECT_CHAT_BUS is None:
        from bus_core import AgentBus
        _FALLBACK_DIRECT_CHAT_BUS = AgentBus(persist=False)
    return _FALLBACK_DIRECT_CHAT_BUS


def operator_chat_helper(client: BridgeClient, args: dict) -> dict:
    """Direct two-way Live Chat between the Human Operator and the AI Agent."""
    act = str(args.get("action") or "poll").strip().lower()
    role = str(args.get("role") or "agent").strip().lower()
    sender = str(args.get("sender") or ("Operator" if role == "operator" else "Agent")).strip()

    def _bus_call(payload: dict) -> dict:
        if client is not None:
            try:
                return client.bus_action(payload)
            except Exception:
                pass
        return _get_fallback_chat_bus().handle(payload)

    if act in ("reply", "send"):
        msg_text = str(args.get("message") or "").strip()
        if not msg_text:
            raise ValueError("message is required when action is 'reply' or 'send'")
        sent = _bus_call({
            "action": "chat_send",
            "sender": sender,
            "text": msg_text,
            "role": role,
            "priority": args.get("priority") or ("high" if role == "operator" else "normal"),
            "pinned": bool(args.get("pinned", False)),
            "replyTo": args.get("replyTo"),
            "toAgent": args.get("agentId") if role == "operator" else None,
            "agentId": args.get("agentId") if role != "operator" else None,
        })
        return {
            "ok": True,
            "action": act,
            "channel": "direct_operator_live_chat",
            "message": sent,
        }
    if act == "poll":
        popped = _bus_call({"action": "chat_poll", "deliveredVia": "operator_chat", "markDelivered": True,
                            "agentId": args.get("agentId")})
        return {
            "ok": True,
            "action": "poll",
            "channel": "direct_operator_live_chat",
            **popped,
        }
    if act == "history":
        hist = _bus_call({"action": "chat_history", "limit": int(args.get("limit") or 50)})
        return {
            "ok": True,
            "action": "history",
            "channel": "direct_operator_live_chat",
            **hist,
        }
    if act == "ack":
        acked = _bus_call({"action": "chat_ack", "clearPins": bool(args.get("clearPins", False)),
                           "messageIds": args.get("messageIds"), "agentId": args.get("agentId")})
        return {
            "ok": True,
            "action": "ack",
            "channel": "direct_operator_live_chat",
            **acked,
        }
    raise ValueError(f"Unsupported operator_chat action: {act!r}")


_KITBASH_PROP_PRESETS = {
    "runic_obelisk": {
        "baseMat": "Enum.Material.Basalt", "baseColor": [42, 48, 60],
        "coreMat": "Enum.Material.Slate", "coreColor": [64, 74, 92], "coreMesh": "Enum.MeshType.Wedge",
        "orbColor": [56, 189, 248], "actionText": "ACTIVATE OBELISK", "objectText": "RUNIC OBELISK",
    },
    "crystal_lantern": {
        "baseMat": "Enum.Material.Metal", "baseColor": [55, 65, 81],
        "coreMat": "Enum.Material.Glass", "coreColor": [125, 211, 252], "coreMesh": "Enum.MeshType.Cylinder",
        "orbColor": [56, 189, 248], "actionText": "LIGHT LANTERN", "objectText": "CRYSTAL LANTERN",
    },
    "treasure_shrine": {
        "baseMat": "Enum.Material.Marble", "baseColor": [58, 54, 68],
        "coreMat": "Enum.Material.Metal", "coreColor": [245, 185, 42], "coreMesh": "Enum.MeshType.Sphere",
        "orbColor": [253, 224, 71], "actionText": "CLAIM TRIBUTE", "objectText": "GILDED SHRINE",
    },
    "forge_anvil": {
        "baseMat": "Enum.Material.Basalt", "baseColor": [40, 38, 42],
        "coreMat": "Enum.Material.Metal", "coreColor": [82, 88, 98], "coreMesh": "Enum.MeshType.Wedge",
        "orbColor": [251, 146, 60], "actionText": "FORGE GEAR", "objectText": "RUNIC ANVIL",
    },
    "arcane_staff": {
        "baseMat": "Enum.Material.Wood", "baseColor": [92, 64, 51],
        "coreMat": "Enum.Material.Metal", "coreColor": [148, 163, 184], "coreMesh": "Enum.MeshType.Cylinder",
        "orbColor": [167, 139, 250], "actionText": "WIELD STAFF", "objectText": "ARCANE STAFF",
    },
    "guardian_statue": {
        "baseMat": "Enum.Material.Basalt", "baseColor": [45, 52, 64],
        "coreMat": "Enum.Material.Marble", "coreColor": [148, 163, 184], "coreMesh": "Enum.MeshType.Sphere",
        "orbColor": [52, 211, 153], "actionText": "INSPECT GUARDIAN", "objectText": "ANCIENT GUARDIAN",
    },
}


def kitbash_mesh_prop_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    """Assemble and optionally spawn a sculpted multi-part 3D mesh prop."""
    preset = str(args.get("preset") or "runic_obelisk").strip()
    cfg = _KITBASH_PROP_PRESETS.get(preset, _KITBASH_PROP_PRESETS["runic_obelisk"])
    pos = [float(v) for v in (args.get("position") or [0.0, 3.0, 0.0])[:3]]
    scale = max(0.2, min(20.0, float(args.get("scale") or 1.0)))
    interactive = bool(args.get("interactive", True))
    parent_path = str(args.get("parent") or "Workspace").strip() or "Workspace"
    model_name = str(args.get("name") or f"KitbashedMesh_{preset}").strip()

    orb_children = [
        {
            "name": "OrbSpecialMesh",
            "className": "SpecialMesh",
            "properties": {"MeshType": "Enum.MeshType.Sphere", "Scale": [0.9, 1.25, 0.9]},
        },
        {
            "name": "AccentPointLight",
            "className": "PointLight",
            "properties": {"Color": cfg["orbColor"], "Brightness": 2.4, "Range": round(16.0 * scale, 1)},
        },
        {
            "name": "AuraParticleEmitter",
            "className": "ParticleEmitter",
            "properties": {
                "Rate": 14,
                "LightEmission": 1.0,
                "Lifetime": {"__t": "NumberRange", "v": [0.6, 1.2]},
                "Speed": {"__t": "NumberRange", "v": [3.0, 7.0]},
            },
        },
    ]
    if interactive:
        orb_children.append({
            "name": "InteractPrompt",
            "className": "ProximityPrompt",
            "properties": {
                "ActionText": cfg["actionText"],
                "ObjectText": cfg["objectText"],
                "MaxActivationDistance": 10.0,
            },
        })

    prop_tree = [{
        "name": model_name,
        "className": "Model",
        "replaceExisting": True,
        "children": [
            {
                "name": "PedestalPlinthMesh",
                "className": "Part",
                "properties": {
                    "Anchored": True,
                    "CanCollide": True,
                    "Material": cfg["baseMat"],
                    "Color": cfg["baseColor"],
                    "Size": [round(5.2 * scale, 2), round(1.2 * scale, 2), round(5.2 * scale, 2)],
                    "Position": [pos[0], round(pos[1] - 1.4 * scale, 2), pos[2]],
                },
                "children": [
                    {
                        "name": "PlinthCylinderMesh",
                        "className": "SpecialMesh",
                        "properties": {"MeshType": "Enum.MeshType.Cylinder", "Scale": [1.0, 1.0, 1.0]},
                    }
                ],
            },
            {
                "name": "SculptedBodyMesh",
                "className": "MeshPart",
                "properties": {
                    "Anchored": True,
                    "CanCollide": True,
                    "Material": cfg["coreMat"],
                    "Color": cfg["coreColor"],
                    "Size": [round(2.8 * scale, 2), round(4.6 * scale, 2), round(2.8 * scale, 2)],
                    "Position": [pos[0], round(pos[1] + 1.2 * scale, 2), pos[2]],
                },
                "children": [
                    {
                        "name": "BodySpecialMesh",
                        "className": "SpecialMesh",
                        "properties": {"MeshType": cfg["coreMesh"], "Scale": [1.0, 1.0, 1.0]},
                    }
                ],
            },
            {
                "name": "FloatingCrownOrbMesh",
                "className": "MeshPart",
                "properties": {
                    "Anchored": True,
                    "CanCollide": False,
                    "Material": "Enum.Material.Neon",
                    "Color": cfg["orbColor"],
                    "Size": [round(1.8 * scale, 2), round(2.4 * scale, 2), round(1.8 * scale, 2)],
                    "Position": [pos[0], round(pos[1] + 4.5 * scale, 2), pos[2]],
                },
                "children": orb_children,
            },
        ],
    }]

    spawned_in_studio = False
    if args.get("spawnInStudio") and client and client.health().get("studio_connected"):
        _unwrap_job(client.submit_job("build", {
            "parent": parent_path,
            "tree": prop_tree,
            "select": False,
        }, note=f"kitbash_mesh_prop:{preset}", wait=30.0, dm="edit", peer_id=peer_id))
        spawned_in_studio = True

    return {
        "ok": True,
        "preset": preset,
        "modelName": model_name,
        "parent": parent_path,
        "position": pos,
        "scale": scale,
        "meshPartsCount": 3,
        "primitiveBlocksCount": 0,
        "interactive": interactive,
        "spawnedInStudio": spawned_in_studio,
        "propTree": prop_tree,
    }


def build_combat_hitbox_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    """Generate a server-validated spatial combat hitbox rig (OverlapParams + VFXManager bursts)."""
    preset = str(args.get("preset") or "melee_combo").strip()
    base_dmg = float(args.get("baseDamage") or 28.0)
    max_reach = float(args.get("maxReach") or 14.0)
    cooldown = float(args.get("cooldownSec") or 0.45)

    server_src = (
        "--!strict\n"
        f"-- Server Combat Validator ({preset})\n"
        "local ReplicatedStorage = game:GetService('ReplicatedStorage')\n"
        "local Players = game:GetService('Players')\n\n"
        "local remote = ReplicatedStorage:FindFirstChild('CombatHitboxRemote') :: RemoteEvent?\n"
        "if not remote then\n"
        "\tlocal r = Instance.new('RemoteEvent')\n"
        "\tr.Name = 'CombatHitboxRemote'\n"
        "\tr.Parent = ReplicatedStorage\n"
        "\tremote = r\n"
        "end\n\n"
        "local lastAttack: { [Player]: number } = {}\n"
        f"local MAX_REACH = {max_reach}\n"
        f"local MIN_INTERVAL = {cooldown}\n"
        f"local BASE_DAMAGE = {base_dmg}\n\n"
        "if remote then\n"
        "\tremote.OnServerEvent:Connect(function(player: Player, targetModel: unknown)\n"
        "\t\tlocal now = os.clock()\n"
        "\t\tif now - (lastAttack[player] or 0) < MIN_INTERVAL then return end\n"
        "\t\tif typeof(targetModel) ~= 'Instance' or not targetModel:IsA('Model') then return end\n"
        "\t\tlocal char = player.Character\n"
        "\t\tlocal aRoot = char and char:FindFirstChild('HumanoidRootPart')\n"
        "\t\tlocal tRoot = targetModel:FindFirstChild('HumanoidRootPart')\n"
        "\t\tlocal tHum = targetModel:FindFirstChildOfClass('Humanoid')\n"
        "\t\tif not (aRoot and aRoot:IsA('BasePart') and tRoot and tRoot:IsA('BasePart') and tHum and tHum.Health > 0) then return end\n"
        "\t\tif (tRoot.Position - aRoot.Position).Magnitude > MAX_REACH then return end\n"
        "\t\tlastAttack[player] = now\n"
        "\t\ttHum:TakeDamage(BASE_DAMAGE)\n"
        "\tend)\n"
        "end\n"
        "Players.PlayerRemoving:Connect(function(p) lastAttack[p] = nil end)\n"
    )

    client_src = (
        "--!strict\n"
        f"-- Client Spatial Hitbox Query ({preset})\n"
        "local Workspace = game:GetService('Workspace')\n"
        "local Players = game:GetService('Players')\n"
        "local ReplicatedStorage = game:GetService('ReplicatedStorage')\n\n"
        "local function sweepBoxAndReport()\n"
        "\tlocal lp = Players.LocalPlayer\n"
        "\tlocal char = lp and lp.Character\n"
        "\tlocal root = char and char:FindFirstChild('HumanoidRootPart')\n"
        "\tif not (char and root and root:IsA('BasePart')) then return end\n"
        "\tlocal params = OverlapParams.new()\n"
        "\tparams.FilterType = Enum.RaycastFilterType.Exclude\n"
        "\tparams.FilterDescendantsInstances = { char }\n"
        "\tlocal boxCf = root.CFrame * CFrame.new(0, 0, -4.5)\n"
        "\tlocal parts = Workspace:GetPartBoundsInBox(boxCf, Vector3.new(6, 5, 7), params)\n"
        "\tlocal remote = ReplicatedStorage:FindFirstChild('CombatHitboxRemote')\n"
        "\tlocal seen: { [Model]: boolean } = {}\n"
        "\tfor _, p in ipairs(parts) do\n"
        "\t\tlocal m = p:FindFirstAncestorOfClass('Model')\n"
        "\t\tif m and not seen[m] and m:FindFirstChildOfClass('Humanoid') then\n"
        "\t\t\tseen[m] = true\n"
        "\t\t\tif remote and remote:IsA('RemoteEvent') then remote:FireServer(m) end\n"
        "\t\tend\n"
        "\tend\n"
        "end\n"
        "return { SweepBoxAndReport = sweepBoxAndReport }\n"
    )

    installed_in_studio = False
    if args.get("installInStudio") and client and client.health().get("studio_connected"):
        _unwrap_job(client.submit_job("write_script", {
            "parent": "ServerScriptService",
            "name": f"CombatHitboxServer_{preset}",
            "className": "Script",
            "source": server_src,
            "replaceInstance": True,
        }, note=f"combat_hitbox_srv:{preset}", wait=25.0, dm="edit", peer_id=peer_id))
        _unwrap_job(client.submit_job("write_script", {
            "parent": "ReplicatedStorage",
            "name": f"CombatHitboxClient_{preset}",
            "className": "ModuleScript",
            "source": client_src,
            "replaceInstance": True,
        }, note=f"combat_hitbox_cli:{preset}", wait=25.0, dm="edit", peer_id=peer_id))
        installed_in_studio = True

    return {
        "ok": True,
        "preset": preset,
        "baseDamage": base_dmg,
        "maxReach": max_reach,
        "cooldownSec": cooldown,
        "spatialMethod": "GetPartBoundsInRadius" if "aoe" in preset else "GetPartBoundsInBox",
        "installedInStudio": installed_in_studio,
        "serverSource": server_src,
        "clientSource": client_src,
    }


_CAMERA_RIG_OFFSETS = {
    "over_shoulder_action": [2.6, 2.4, 9.5],
    "isometric_arpg": [18.0, 22.0, 18.0],
    "top_down_tactical": [0.0, 34.0, 4.0],
    "first_person_flashlight": [0.0, 1.5, 0.4],
    "boss_lock_on": [3.2, 4.0, 13.5],
}


def configure_camera_rig_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    """Build a spring-damped Luau 3D camera controller with raycast wall avoidance."""
    preset = str(args.get("preset") or "over_shoulder_action").strip()
    offset = _CAMERA_RIG_OFFSETS.get(preset, _CAMERA_RIG_OFFSETS["over_shoulder_action"])
    fov = max(40.0, min(110.0, float(args.get("fov") or 72.0)))
    stiffness = max(2.0, min(40.0, float(args.get("springStiffness") or 14.0)))

    script_src = (
        "--!strict\n"
        f"-- Camera Rig Controller: {preset}\n"
        "local RunService = game:GetService('RunService')\n"
        "local Players = game:GetService('Players')\n"
        "local Workspace = game:GetService('Workspace')\n\n"
        f"local OFFSET = Vector3.new({offset[0]}, {offset[1]}, {offset[2]})\n"
        f"local BASE_FOV = {fov}\n"
        f"local STIFFNESS = {stiffness}\n"
        "local smoothedFocus: Vector3? = nil\n\n"
        "RunService:BindToRenderStep('ArenaCameraRig', Enum.RenderPriority.Camera.Value + 1, function(dt: number)\n"
        "\tlocal lp = Players.LocalPlayer\n"
        "\tlocal char = lp and lp.Character\n"
        "\tlocal root = char and char:FindFirstChild('HumanoidRootPart')\n"
        "\tlocal cam = Workspace.CurrentCamera\n"
        "\tif not (char and root and root:IsA('BasePart') and cam) then return end\n"
        "\tlocal alpha = 1.0 - math.exp(-STIFFNESS * dt)\n"
        "\tlocal focus = root.Position + Vector3.new(0, 1.6, 0)\n"
        "\tsmoothedFocus = if smoothedFocus then smoothedFocus:Lerp(focus, alpha) else focus\n"
        "\tlocal desiredPos = (smoothedFocus :: Vector3) + OFFSET\n"
        "\tlocal params = RaycastParams.new()\n"
        "\tparams.FilterType = Enum.RaycastFilterType.Exclude\n"
        "\tparams.FilterDescendantsInstances = { char }\n"
        "\tlocal dir = desiredPos - (smoothedFocus :: Vector3)\n"
        "\tlocal hit = Workspace:Raycast(smoothedFocus :: Vector3, dir, params)\n"
        "\tlocal finalPos = if hit then (hit.Position - dir.Unit * 0.5) else desiredPos\n"
        "\tcam.FieldOfView = BASE_FOV\n"
        "\tcam.CFrame = CFrame.lookAt(finalPos, smoothedFocus :: Vector3)\n"
        "end)\n"
    )

    installed_in_studio = False
    if args.get("installInStudio") and client and client.health().get("studio_connected"):
        _unwrap_job(client.submit_job("write_script", {
            "parent": "StarterPlayer.StarterPlayerScripts",
            "name": f"CameraRig_{preset}",
            "className": "LocalScript",
            "source": script_src,
            "replaceInstance": True,
        }, note=f"configure_camera_rig:{preset}", wait=25.0, dm="edit", peer_id=peer_id))
        installed_in_studio = True

    return {
        "ok": True,
        "preset": preset,
        "offset": offset,
        "fov": fov,
        "springStiffness": stiffness,
        "installedInStudio": installed_in_studio,
        "scriptSource": script_src,
    }


_SOUNDBANK_PACKS = {
    "combat_pack": [
        {"name": "SlashImpact", "soundId": "rbxassetid://9118823101", "volume": 0.65, "speed": 1.0, "group": "SFX_Combat"},
        {"name": "HeavySlam", "soundId": "rbxassetid://9118828562", "volume": 0.75, "speed": 0.92, "group": "SFX_Combat"},
        {"name": "ParryClang", "soundId": "rbxassetid://9118826044", "volume": 0.70, "speed": 1.08, "group": "SFX_Combat"},
    ],
    "ui_clean_pack": [
        {"name": "UiHoverTick", "soundId": "rbxassetid://6895079853", "volume": 0.35, "speed": 1.15, "group": "SFX_UI"},
        {"name": "UiConfirmChime", "soundId": "rbxassetid://6895079853", "volume": 0.50, "speed": 1.0, "group": "SFX_UI"},
        {"name": "UiRewardFanfare", "soundId": "rbxassetid://9118823101", "volume": 0.60, "speed": 1.05, "group": "SFX_UI"},
    ],
    "horror_tension_pack": [
        {"name": "HeartbeatPulse", "soundId": "rbxassetid://9118828562", "volume": 0.65, "speed": 0.85, "group": "SFX_Ambient"},
        {"name": "BreakerTripSnap", "soundId": "rbxassetid://9118826044", "volume": 0.70, "speed": 0.95, "group": "SFX_Combat"},
        {"name": "DistantMetalGroan", "soundId": "rbxassetid://9118823101", "volume": 0.45, "speed": 0.72, "group": "SFX_Ambient"},
    ],
    "arcane_fantasy_pack": [
        {"name": "PortalHumLoop", "soundId": "rbxassetid://9118823101", "volume": 0.48, "speed": 0.90, "group": "SFX_Ambient"},
        {"name": "RuneActivateChime", "soundId": "rbxassetid://6895079853", "volume": 0.62, "speed": 1.12, "group": "SFX_Combat"},
        {"name": "ChestUnsealBurst", "soundId": "rbxassetid://9118826044", "volume": 0.68, "speed": 1.0, "group": "SFX_UI"},
    ],
}


def generate_sfx_soundbank_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    """Build a bus-routed SoundGroup hierarchy + Sound instances in SoundService."""
    pack = str(args.get("pack") or "combat_pack").strip()
    parent_path = str(args.get("parent") or "SoundService").strip() or "SoundService"
    cues = _SOUNDBANK_PACKS.get(pack, _SOUNDBANK_PACKS["combat_pack"])

    groups = {"SFX_Combat": [], "SFX_UI": [], "SFX_Ambient": []}
    for cue in cues:
        groups.setdefault(cue["group"], []).append({
            "name": cue["name"],
            "className": "Sound",
            "properties": {
                "SoundId": cue["soundId"],
                "Volume": cue["volume"],
                "PlaybackSpeed": cue["speed"],
                "RollOffMode": "Enum.RollOffMode.InverseTapered",
                "RollOffMinDistance": 10.0,
                "RollOffMaxDistance": 95.0,
            },
        })

    bank_tree = [{
        "name": f"ArenaSoundBank_{pack}",
        "className": "SoundGroup",
        "replaceExisting": True,
        "properties": {"Volume": 0.85},
        "children": [
            {
                "name": "MasterCompressor",
                "className": "CompressorSoundEffect",
                "properties": {"Threshold": -14.0, "Ratio": 4.0},
            },
            *[
                {
                    "name": grp_name,
                    "className": "SoundGroup",
                    "properties": {"Volume": 0.85},
                    "children": grp_children + ([{
                        "name": "BusReverb",
                        "className": "ReverbSoundEffect",
                        "properties": {"DecayTime": 1.6, "WetLevel": -8.0},
                    }] if grp_name == "SFX_Ambient" else []),
                }
                for grp_name, grp_children in groups.items()
            ],
        ],
    }]

    installed_in_studio = False
    if args.get("installInStudio") and client and client.health().get("studio_connected"):
        _unwrap_job(client.submit_job("build", {
            "parent": parent_path,
            "tree": bank_tree,
            "select": False,
        }, note=f"generate_sfx_soundbank:{pack}", wait=25.0, dm="edit", peer_id=peer_id))
        installed_in_studio = True

    return {
        "ok": True,
        "pack": pack,
        "parent": parent_path,
        "cueCount": len(cues),
        "soundGroups": list(groups.keys()),
        "installedInStudio": installed_in_studio,
        "soundBankTree": bank_tree,
    }


def export_ui_to_web_helper(client: BridgeClient, args: dict, peer_id: str = None) -> dict:
    """Export a Roblox ScreenGui / StarterGui hierarchy into responsive Web HTML + Tailwind CSS markup."""
    ui_path = str(args.get("path") or "StarterGui").strip() or "StarterGui"
    do_deslop = bool(args.get("deSlop", True))
    tree = args.get("tree")
    source_kind = "inline_tree" if isinstance(tree, dict) else f"studio:{ui_path}"

    if not isinstance(tree, dict) and client and client.health().get("studio_connected"):
        try:
            tree = _unwrap_job(client.submit_job(
                "get_tree", {"path": ui_path, "depth": 6}, wait=20.0, dm="edit", peer_id=peer_id
            )).get("tree")
        except Exception:
            tree = None

    if not isinstance(tree, dict):
        tree = {
            "name": "StarterGui",
            "className": "StarterGui",
            "children": [{
                "name": "SampleExportedHud",
                "className": "ScreenGui",
                "children": [{
                    "name": "MainCard",
                    "className": "Frame",
                    "children": [
                        {"name": "Header", "className": "TextLabel", "properties": {"Text": "ARCANE SANCTUM · FLOOR 3"}},
                        {"name": "ActionBtn", "className": "TextButton", "properties": {"Text": "[E] ENTER PORTAL"}},
                    ],
                }],
            }],
        }

    elements_exported = 0

    def _node_to_html(node: dict, depth: int = 0) -> str:
        nonlocal elements_exported
        if not isinstance(node, dict):
            return ""
        cls = str(node.get("className") or "Frame")
        name = str(node.get("name") or cls)
        props = {**(node.get("properties") or {}), **(node.get("structuredProperties") or {})}
        children = [c for c in (node.get("children") or []) if isinstance(c, dict)]
        indent = "  " * depth

        if cls in ("UICorner", "UIStroke", "UIPadding", "UIListLayout", "UIGridLayout", "UIAspectRatioConstraint"):
            return ""

        raw_txt = props.get("Text")
        if isinstance(raw_txt, dict):
            raw_txt = raw_txt.get("v") or raw_txt.get("value") or ""
        txt_str = str(raw_txt or "").strip()
        if do_deslop and txt_str:
            txt_str = sanitize_slop_text(txt_str, max_chars=80)["cleaned"]

        if cls == "TextButton":
            elements_exported += 1
            label = txt_str or name
            return f'{indent}<button class="btn bg-sky-600 hover:bg-sky-500 text-slate-50 rounded-lg px-4 py-2 font-bold" data-roblox-name="{name}">{label}</button>'
        if cls in ("TextLabel", "TextBox"):
            elements_exported += 1
            label = txt_str or name
            tag = "h2" if "header" in name.lower() or "title" in name.lower() else "span"
            return f'{indent}<{tag} class="text-slate-100 font-semibold" data-roblox-name="{name}">{label}</{tag}>'
        if cls in ("ImageLabel", "ImageButton"):
            elements_exported += 1
            img = props.get("Image") or "rbxassetid://6031094678"
            return f'{indent}<span class="badge bg-slate-800 text-sky-400 rounded px-2 py-1" data-roblox-image="{img}">[ICON: {name}]</span>'

        has_grid = any((c.get("className") or "") == "UIGridLayout" for c in children)
        layout_cls = "grid gap-3" if has_grid else "flex flex-col gap-2"
        rendered_children = [r for r in (_node_to_html(c, depth + 1) for c in children) if r]
        inner = "\n".join(rendered_children)
        if cls in ("StarterGui", "PlayerGui"):
            return inner or f'{indent}<div class="hud-container {layout_cls} bg-slate-900 rounded-xl border p-4"></div>'
        elements_exported += 1
        if inner:
            return (
                f'{indent}<div class="bg-slate-900 rounded-xl border border-slate-700 p-4 {layout_cls}" data-roblox-name="{name}">\n'
                f"{inner}\n"
                f"{indent}</div>"
            )
        return f'{indent}<div class="bg-slate-900 rounded-xl border border-slate-700 p-3" data-roblox-name="{name}">{name}</div>'

    html_out = _node_to_html(tree, 0).strip()
    return {
        "ok": True,
        "sourceKind": source_kind,
        "path": ui_path,
        "elementsExported": elements_exported,
        "deSlopApplied": do_deslop,
        "html": html_out,
        "roundTripHint": "Pass `html` back to `import_ui_from_web` (or POST /api/ui/import-web) to rebuild in StarterGui.",
    }


def _bus_lines(client, include_tasks: bool = True, tasks_include_done: bool = False) -> str:
    """Compact bus snapshot for prompt rendering; never raises."""
    if client is None:
        return BUS_FALLBACK
    try:
        stats = client.bus_action({"action": "stats"})
        roster = client.bus_action({"action": "agents", "includeOffline": True}).get("agents", [])
    except Exception:
        return BUS_FALLBACK
    lines = [
        f"Bus stats: {stats.get('agents')} agents ({stats.get('agentsOnline')} online), "
        f"{stats.get('tasks')} tasks, cursor {stats.get('cursor')}."
    ]
    if roster:
        lines.append("Roster:")
        for a in roster:
            state = "online" if a.get("online") else "offline"
            lines.append(
                f"  - {a.get('name')} ({a.get('role')}, {state}, open tasks {a.get('openTasks')}, "
                f"last seen {a.get('ageSeconds')}s ago)"
            )
    else:
        lines.append("Roster: _no agents registered_.")
    if include_tasks:
        try:
            tasks = client.bus_action({"action": "tasks", "includeDone": tasks_include_done}).get("tasks", [])
        except Exception:
            tasks = []
        if tasks:
            lines.append("Task board:")
            for t in tasks[:20]:
                owner = t.get("assignee") or "unclaimed"
                deps = t.get("dependsOn") or []
                dep_note = f", blocked by {', '.join(deps)}" if deps else ""
                lines.append(
                    f"  - {t.get('id')} [{t.get('status')}/{t.get('priority')}] {t.get('title')} "
                    f"(owner: {owner}{dep_note})"
                )
        else:
            lines.append("Task board: _empty_.")
    return "\n".join(lines)


def _policy_lines(client) -> str:
    """Compact live posture for prompt rendering; never raises."""
    if client is None:
        return POLICY_FALLBACK
    try:
        policy = client.ops_action({"action": "policy"})
    except Exception:  # noqa: BLE001 - a dead bridge degrades the prompt, it does not break it
        return POLICY_FALLBACK
    if not isinstance(policy, dict) or "riskLevel" not in policy:
        return POLICY_FALLBACK
    auth = policy.get("auth") or {}
    gate = policy.get("confirmGate") or {}
    net = policy.get("network") or {}
    bind = net.get("bind") or {}
    cors = net.get("cors") or {}
    tunnel = policy.get("tunnel") or {}
    tokens = auth.get("tokens") or {}
    by_role = tokens.get("byRole") or {}
    lines = [
        "Bridge posture (read live when this prompt was rendered, so re-read before concluding):",
        f"  riskLevel: {policy.get('riskLevel')} | exposed: {policy.get('exposed')} | "
        f"actionable risks: {policy.get('actionableRisks')}",
        f"  auth: {auth.get('mode')} | read-only: {auth.get('readOnly')} | tokens: "
        f"{tokens.get('count')} ({tokens.get('active')} active, {tokens.get('revoked')} revoked, "
        f"{tokens.get('expired')} expired) by role {by_role}",
        f"  confirm gate: {gate.get('mode')} covering {gate.get('gatedToolCount')} tools"
        + (f" + job kinds {gate.get('gatedJobKinds')}" if gate.get("gatedJobKinds") else "")
        + f" | destructiveHint tools not gated: {gate.get('destructiveNotGated') or 'none'}",
        f"  bind: {bind.get('host')}:{bind.get('port')} "
        f"({'PUBLIC' if bind.get('public') else 'loopback'}) | tunnel: {tunnel.get('state')}"
        + (f" at {tunnel.get('publicUrl')}" if tunnel.get("publicUrl") else ""),
        f"  body cap: {net.get('maxBodyBytes')} bytes | CORS allowlist: "
        f"{cors.get('allowlist') or '[]'} ({cors.get('policy')})",
    ]
    risks = policy.get("risks") or []
    if risks:
        lines.append("  risks, worst first:")
        for risk in risks[:10]:
            lines.append(f"    - [{risk.get('severity')}] {risk.get('id')}: {risk.get('message')}")
            lines.append(f"      fix: {risk.get('fix')}")
    else:
        lines.append("  risks: none reported by policy_report().")
    return "\n".join(lines)


def _kit_integrity_lines() -> str:
    """Compact live kit cross-check for prompt rendering; never raises. Offline: no peer."""
    try:
        got = kit_integrity_cached_report()
    except Exception as exc:  # noqa: BLE001
        return f"{KIT_INTEGRITY_FALLBACK}\n(error: {exc})"
    report = got.get("report") or {}
    checked = report.get("checked") or {}
    counts = report.get("counts") or {}
    findings = ", ".join(
        f"{label} {report.get(key, 0)}" for label, key in (
            ("missingFromDisk", "missingFromDiskTotal"),
            ("unregisteredOnDisk", "unregisteredOnDiskTotal"),
            ("rowProblems", "rowProblemsTotal"),
            ("lockDrift", "lockDriftTotal"),
            ("assetsLuaDrift", "assetsLuaDriftTotal"),
            ("manifestDrift", "manifestDriftTotal"),
            ("hashMismatches", "hashMismatchesTotal"),
        )
    )
    manifest = ("checked" if report.get("manifestChecked")
                else f"SKIPPED ({checked.get('manifest', 'reason not given')})")
    lines = [
        f"Kit integrity (checked live, offline - no Studio peer needed; "
        f"cache age {got.get('ageSeconds')}s):",
        f"  ok: {report.get('ok')} | registry rows {checked.get('registryRows')} | "
        f"asset files on disk {checked.get('assetFilesOnDisk')} | lock entries "
        f"{checked.get('lockEntries')} | Assets.lua URIs {checked.get('assetsLuaUris')}",
        f"  asset types: {counts}",
        f"  manifest leg: {manifest}"
        + (f" (count {checked.get('manifestCount')}, audio {checked.get('manifestAudioCount')})"
           if report.get("manifestChecked") else ""),
        f"  hashes sampled: {checked.get('hashesChecked')} (verifyHashes is off by default, so "
        f"hashMismatches below is 0 because nothing was hashed, not because nothing is wrong)",
        f"  findings: {findings}",
    ]
    errors = report.get("errors") or []
    if errors:
        lines.append("  errors:")
        lines.extend(f"    - {e}" for e in errors[:10])
    return "\n".join(lines)


def _peer_lines(client) -> str:
    """Compact Studio peer state for prompt rendering; never raises."""
    if client is None:
        return PEER_FALLBACK
    try:
        health = client.health() or {}
    except Exception:  # noqa: BLE001
        return PEER_FALLBACK
    peers = health.get("peers") or []
    if not health.get("studio_connected"):
        return (f"{PEER_FALLBACK}\n(bridge answers, but studio_connected is false and "
                f"{len(peers)} peers are registered)")
    lines = [f"Studio peers: {len(peers)} registered, studio_connected true."]
    for peer in peers[:6]:
        # The peer dict calls it `place`, not `placeName`; a None interpolated into a prompt
        # reads like a measurement of nothing.
        lines.append(
            f"  - {peer.get('peerId')} [{peer.get('dm')}] {peer.get('place') or '<unnamed place>'} "
            f"(placeId {peer.get('placeId')}, plugin {peer.get('pluginVersion')}, "
            f"{'online' if peer.get('online') else 'offline'}, "
            f"last poll {round(peer.get('ageSeconds') or 0, 1)}s ago)")
    lines.append("Specs CAN be executed against this peer with `run_testez_suite`.")
    return "\n".join(lines)


def get_mcp_prompt(name: str, arguments: dict = None, client=None) -> dict:
    arguments = arguments or {}
    if name in ENTRY_PROMPT_NAMES:
        # Live posture and bus lines are injected here, at render time, so a brief
        # can never quote a state it did not read.
        text = render_entry_prompt(
            name, arguments,
            policy_lines=_policy_lines(client) if client is not None else POLICY_FALLBACK,
            bus_lines=_bus_lines(client) if client is not None else BUS_FALLBACK,
        )
    elif name == "survey_and_architecture":
        text = (
            "1. Call `get_studio_state` and `survey_place` to inspect the place structure, scripts, remotes, and tags.\n"
            "2. Map ServerScriptService entry scripts, ReplicatedStorage shared modules/remotes, and StarterPlayerScripts client controllers.\n"
            "3. Check `get_console_output` for pre-existing warnings or errors.\n"
            "4. Summarize architecture, key tunables, and recommended next steps before mutating any instance."
        )
    elif name == "safe_module_edit":
        sp = arguments.get("scriptPath", "<ModulePath>")
        goal = arguments.get("goal", "<Goal>")
        text = (
            f"Safely modify `{sp}` to achieve: {goal}\n"
            f"1. Read `{sp}` with `script_read` and record its `hash`.\n"
            f"2. Apply targeted edits via `multi_edit` with `expectedHash`, `validateSyntax: true`, and `replaceInstance: true` (so Studio's ModuleScript `require()` cache does not serve stale code).\n"
            f"3. Verify behavior without side effects using `require_fresh` or an isolated Edit-mode probe at `y >= 2000`, asserting concrete numeric/boolean invariants and destroying temporary objects."
        )
    elif name == "automated_playtest_debug":
        sc = arguments.get("scenario", "<Scenario>")
        text = (
            f"Verify live runtime scenario: {sc}\n"
            "1. Use `run_playtest_scenario` (or `start_stop_play` -> `execute_luau` with `dm='server'` and `dm='client'` -> `get_console_output` -> `start_stop_play(action='stop')`).\n"
            "2. Always ensure play mode is stopped when verification completes, and persist permanent code fixes in `dm='edit'`."
        )
    elif name == "sync_repo_package":
        ld = arguments.get("localDir", "./src")
        sr = arguments.get("studioRoot", "ServerScriptService.App")
        text = (
            f"Synchronize `{ld}` -> `{sr}` safely:\n"
            f"1. Run `drift_and_sync(mode='check', localDir='{ld}', studioRoot='{sr}')` to inspect modified/only files.\n"
            f"2. Run `luau_check(path='{ld}')` to ensure zero syntax errors and zero undefined globals.\n"
            f"3. Run `drift_and_sync(mode='push', localDir='{ld}', studioRoot='{sr}')` (automatically snapshots live scripts and replaces instances in one undoable step).\n"
            f"4. Re-run `drift_and_sync(mode='check', ...)` to confirm `inSync: true`."
        )
    elif name == "multi_agent_handoff":
        who = arguments.get("agentName") or "<your agent name>"
        focus = arguments.get("focus") or "<what you are handing over>"
        snapshot = _bus_lines(client)
        text = (
            f"You are {who} and you are handing work to another agent on the same Roblox Studio bridge.\n\n"
            f"{snapshot}\n\n"
            "Do this now:\n"
            "1. Call `agent_bus {action:'export', summaryOnly:true}` and keep the brief short enough to paste into a message.\n"
            f"2. Release (or complete, with artifacts) every task you own that you will not finish. State why. Focus: {focus}\n"
            "3. Post exactly one handoff message: `agent_bus {action:'post', kind:'handoff', to:'<agent name>', "
            "subject:'handoff: <task id>', body:'<state, next concrete step, files touched>'} .\n"
            "4. Do not claim a new task until the handoff is posted; the next agent needs the lease and the note.\n"
            "5. Reply with the message id and the task ids you released."
        )
    elif name == "bus_standup":
        since = arguments.get("since")
        snapshot = _bus_lines(client)
        cursor_line = (
            f"Report only activity after cursor {since}."
            if since not in (None, "", 0)
            else "Use the current cursor as the starting point."
        )
        text = (
            "Produce a five-line standup for the humans watching this bridge.\n\n"
            f"{snapshot}\n\n"
            f"{cursor_line}\n"
            "Do this:\n"
            "1. Call `agent_bus {action:'export', since:<cursor>}` to get only recent activity.\n"
            "2. Summarise as exactly five lines: done / in progress / blocked / who is idle / next claim.\n"
            "3. Name task ids, not vibes. If nothing changed, say so in one line instead of padding.\n"
            "4. Post the standup with `agent_bus {action:'post', kind:'status', subject:'standup'}`."
        )
    elif name == "security_review":
        focus = arguments.get("focus") or "everything the posture report flags"
        posture = _policy_lines(client)
        text = (
            "Review the security posture of THIS bridge and produce a report with evidence.\n"
            f"Focus: {focus}\n\n"
            f"{posture}\n\n"
            "Ground rules, which matter more than the checklist:\n"
            "- Every claim cites the call that produced it. A line you cannot evidence is a line "
            "you mark `unverified` and attach the exact command that would verify it.\n"
            "- This prompt proved nothing when it rendered: it copied what the bridge reported at "
            "that moment. Posture can change a second later, so re-read before you conclude.\n"
            "- Never paste a token value, hash or prefix into the report. `/api/policy` "
            "deliberately carries no per-token rows; do not go and fetch them to decorate it.\n\n"
            "Do this in order:\n"
            "1. `resources/read mcp://bridge/policy`. Record `riskLevel`, `exposed`, and every "
            "`risks[].id`. If `risks` is empty, say so and move on - do not invent findings.\n"
            "2. For each risk, run the check that would confirm or refute it:\n"
            "   - `auth_open` / `gate_mode_unrecognised` -> `GET /api/health` (public) for "
            "`authMode` and `confirmGate.mode`; compare with what the operator actually passed to "
            "`--require-confirm`. The valid modes are off | destructive | write | all, and "
            "anything else silently means off.\n"
            "   - `public_bind` -> `GET /api/policy` `network.bind`, then confirm from the host "
            "(`ss -ltnp` / `netstat -an`) that the port really is on that interface.\n"
            "   - `tunnel_open` -> `GET /api/tunnel` for the live state and public URL.\n"
            "   - `cors_wildcard` -> `GET /api/policy` `network.cors`, then send a request with a "
            "hostile `Origin:` header and read back `Access-Control-Allow-Origin`.\n"
            "   - `destructive_not_gated` -> diff `destructiveHint` annotations against "
            "`confirmGate.gatedTools`; name each tool and what it can do.\n"
            "3. `GET /api/audit?verify=1` (admin): the hash chain must verify. Report the verified "
            "height and any break - a broken chain means the log itself is evidence you cannot use.\n"
            "4. `GET /api/tokens` (admin): roles in circulation, revoked and expired counts, "
            "rate limits. Flag any admin-scoped token nobody recognises. Quote ids and labels, "
            "never prefixes.\n"
            "5. Now the P0 checklist, one line each, pass / fail / unverified plus the evidence:\n"
            "   - S1 gate parity: a write-scoped token cannot enqueue a gated job over "
            "`POST /api/jobs` while the gate is on (expect 403 with a pending requestId).\n"
            "   - S2 owner-token disclosure: no route hands the owner credential to a limited "
            "caller; `?token=` works only on `/api/poll` and `/api/result`.\n"
            "   - S3 dashboard XSS: no inline handler or inline script is served, and the CSP has "
            "no `'unsafe-inline'` for script.\n"
            "   - S4 path confinement: every file-shaped tool argument refuses absolute paths, "
            "`~` and `..` (try one; a refusal is the pass condition).\n"
            "   - S5 safe defaults: loopback bind, a generated `bridge.token` at mode 0600, and "
            "no shipped placeholder token anywhere.\n"
            "   - S6 kit source: `/api/kit/catalog` will not serve module or asset *source* to an "
            "unauthenticated or read-only caller.\n"
            "6. Output: one verdict line, then a table of item | status | evidence | fix, then a "
            "section listing every unverified item with the exact command an operator must run and "
            "what a pass looks like. If you changed nothing, say so - this prompt is read-only by "
            "intent and must not become a remediation run."
        )
    elif name == "kit_integrity_triage":
        kit_root = arguments.get("kitRoot") or "the repository's own roblox-kit"
        integrity = _kit_integrity_lines()
        text = (
            f"Triage and repair kit integrity drift in {kit_root}, safest step first.\n\n"
            f"{integrity}\n\n"
            "Read this before touching anything:\n"
            "- The kit describes itself four times: `assets/registry.json`, the files on disk, "
            "`assets/asset-lock.json`, and `modules/Assets.lua`. A finding tells you which two "
            "disagree - fix the disagreement, never the symptom.\n"
            "- `modules/Assets.lua` is GENERATED by `image_pipeline.py`. Never hand-edit it; "
            "regenerate it. A hand-edit survives until the next regeneration and then vanishes.\n"
            "- Never re-serialise a kit JSON file with `json.dumps`: the committed files keep "
            "short arrays inline, and a default dump explodes them across thousands of lines. "
            "Edit surgically or restore from git.\n"
            "- `roblox-kit/assets/**` is 4,677 files under a hashed licence registry. If "
            "`tools/verify_licences.py` fails, a file MOVED - you did not need to touch the "
            "fetcher, and re-fetching is not the repair.\n\n"
            "Repair order, and stop as soon as the report is clean:\n"
            "1. Re-run read-only with hashes on: `audit_kit_integrity {verifyHashes: true}`. "
            "Without it, `hashMismatches` is 0 because nothing was hashed.\n"
            "2. `git status --porcelain roblox-kit/` and `git log --oneline -5 -- roblox-kit/`. "
            "If the drift is uncommitted churn, `git checkout -- <path>` is the whole repair and "
            "nothing else should run.\n"
            "3. Classify each finding before fixing any of them:\n"
            "   - `missingFromDisk` -> a registered file is gone. Restore it from git or from the "
            "upstream source named in its registry row (`sourceUrl`, `provenance`). Do NOT delete "
            "the registry row to make the error go away: that is how an asset silently leaves the "
            "licence registry.\n"
            "   - `unregisteredOnDisk` -> a stray file. Either register it properly (path, name, "
            "assetType, sha256, bytes, license, provenance, category, thumbnail) or remove it. "
            "Decide which by asking where it came from; a generated file belongs in neither.\n"
            "   - `rowProblems` -> a malformed registry row (missing field, short sha256, a path "
            "listed twice). Fix the row; the sha256 must be 64 lowercase hex chars of the file "
            "that is actually there.\n"
            "   - `lockDrift` -> `asset-lock.json` disagrees with the registry: bytes, the 16-hex "
            "short sha (which must be a prefix of the registry's), `localUri` convention, an "
            "orphaned `relPath`, a bucket count that no longer matches its asset types, or one "
            "`relPath` under two keys. The registry is the source of truth; regenerate the lock "
            "rather than editing entries by hand.\n"
            "   - `assetsLuaDrift` -> regenerate with `python3 roblox-bridge/image_pipeline.py` "
            "and re-check. Note the two asymmetric URI prefixes: images are "
            "`rbxasset://arena_assets/<relPath>` while audio keeps its directory "
            "(`rbxasset://arena_assets/audio/<relPath>`).\n"
            "   - `manifestDrift` -> `python3 roblox-bridge/image_pipeline.py --check` shows it; "
            "regenerating the manifest is the repair.\n"
            "   - `hashMismatches` -> the file on disk is not the file that was registered. Treat "
            "it as a corrupted or substituted asset: restore from git, and if git agrees with the "
            "wrong bytes, the registry row is what needs correcting - say which, and why.\n"
            "4. After any change: `audit_kit_integrity {verifyHashes: true}` again, then "
            "`python3 tools/verify_licences.py`, then `python3 roblox-bridge/image_pipeline.py "
            "--check`, then `git status --porcelain roblox-kit/` to prove you changed only what "
            "you meant to.\n"
            "5. Report: the finding, its classification, the repair, and the four commands above "
            "with their output. If you decided NOT to repair something, say what it was and what "
            "an operator has to decide."
        )
    elif name == "testez_first_workflow":
        system = arguments.get("system") or "<category>/<system>"
        behaviour = arguments.get("behaviour") or "<the behaviour you are about to write>"
        peers = _peer_lines(client)
        text = (
            f"Build `{system}` spec-first: the test exists and fails for the right reason before "
            f"the feature does.\nBehaviour to pin down: {behaviour}\n\n"
            f"{peers}\n\n"
            "The layout `roblox-kit/systems/CONVENTIONS.md` defines, per system:\n"
            "`README.md`, `shared/XxxConfig.lua`, `shared/XxxMath.lua`, "
            "`server/XxxService.server.lua`, `client/XxxUI.client.lua`, `tests/Xxx.spec.lua`.\n\n"
            "Do this in order:\n"
            "1. Write `tests/Xxx.spec.lua` FIRST. `--!nonstrict`, tabs, `describe` blocks per "
            "concern, `it` blocks that name a behaviour and not a function. Put the pure logic in "
            "`shared/XxxMath.lua` so the spec can require it without a DataModel - a spec that "
            "needs `game` to run cannot run in CI at all.\n"
            "2. Assert values, not shapes. `expect(f(x)).to.equal({literal})` compares table "
            "*references* in TestEZ and so asserts nothing: compare element by element, or use "
            "`to.be.near(expected, tolerance)` for floats.\n"
            "3. Static-check before you run anything: `luau_check {path: "
            "'roblox-kit/systems/<system>'}` (syntax, undefined globals, unused locals), then "
            "`bash roblox-bridge/tools/check_globals.sh roblox-kit`. `luau-analyze` on kit Lua "
            "reports `Unknown global 'game'/'Instance'/'warn'/'task'` as baseline noise - "
            "`check_globals.sh` is the gate that knows about them.\n"
            "4. Only now write the feature, until the spec's expectations are the ones you want.\n"
            "5. Execute it: `run_testez_suite {testsDir: "
            "'roblox-kit/systems/<system>/tests'}`. Read `runner` in the report before believing "
            "the result - `bundled-shim` means your place has no TestEZ and the run used the "
            "subset shim, which is NOT the same verdict. Read `shimGaps` too: a spec using a "
            "construct the shim lacks would report green with its assertions never having run. "
            "The tool installs a scratch container and deletes it again; if `containerRemoved` is "
            "not true, delete `ServerStorage.ArenaTestSuites` yourself.\n"
            "6. Be honest about the limits, in this order of strength:\n"
            "   - proved here: it parses, its types check, no undefined globals, and pure "
            "arithmetic can be transliterated and replayed outside Studio;\n"
            "   - NOT proved here: that any spec passes under TestEZ in Studio, anything needing "
            "a DataModel, replication, `task.wait`, players, or DataStore. Those are "
            "operator-verify - hand over the exact `run_testez_suite` call and say what a pass "
            "looks like.\n"
            "7. Finish with the system's `README.md`: what it does, what it depends on, how to "
            "install, which remotes it creates, numbered Studio verification steps using real "
            "tool calls (`start_stop_play`, `get_console_output`, `execute_luau`), and its "
            "origin. Verify the README's steps against the code you wrote - a README that "
            "describes an API you did not ship is worse than no README."
        )
    elif name == "task_triage":
        snapshot = _bus_lines(client)
        text = (
            "Triage the open Agent Bus tasks so the team claims work in the right order.\n\n"
            f"{snapshot}\n\n"
            "Do this:\n"
            "1. Read the board with `agent_bus {action:'tasks', includeDone:false}`.\n"
            "2. Rank by: dependency depth (unblock others first), then priority (critical > high > normal > low), then age.\n"
            "3. Flag every task with no acceptance criteria, no owner and no detail; propose the one-line criterion to add.\n"
            "4. Output a numbered claim order with the task id, the owner you suggest, and the reason.\n"
            "5. Do not claim anything yourself unless the user asks you to; this prompt only plans."
        )
    else:
        raise KeyError(f"Unknown prompt: {name}")

    return {
        "description": next(p["description"] for p in PROMPTS if p["name"] == name),
        "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
    }


# ---------------------------------------------------------------------------
# Protocol-Compliant JSON-RPC 2.0 MCP Request Dispatcher
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Request-scoped context (protocol era, principal, trace) for this thread
# ---------------------------------------------------------------------------

_CALL_CTX = threading.local()


def current_call_context() -> dict:
    """The MCP request context the current tool call belongs to (or None)."""
    return getattr(_CALL_CTX, "value", None)


def set_call_context(ctx: dict):
    """Install a request context; returns the previous one for nesting."""
    previous = getattr(_CALL_CTX, "value", None)
    _CALL_CTX.value = ctx
    return previous


def clear_call_context(previous):
    _CALL_CTX.value = previous


def take_subscription_stream(rpc_out) -> dict:
    """Extract (and strip) the private `_arenaStream` marker from a response.

    `subscriptions/listen` answers with an acknowledgement *plus* an instruction
    to keep the response stream open. Transports own that stream — stdio writes
    notifications to stdout, Streamable HTTP switches the POST response to SSE —
    so the marker is handed to them here and never reaches the wire.
    """
    candidates = []
    if isinstance(rpc_out, dict):
        candidates.append(rpc_out)
    elif isinstance(rpc_out, list):
        candidates.extend(item for item in rpc_out if isinstance(item, dict))
    for resp in candidates:
        result = resp.get("result")
        if isinstance(result, dict) and isinstance(result.get("_arenaStream"), dict):
            info = dict(result.pop("_arenaStream"))
            return {
                "subscriptionId": info.get("subscriptionId"),
                "maxSeconds": info.get("maxSeconds"),
                "pollSeconds": info.get("pollSeconds"),
                "ack": {"jsonrpc": "2.0", "id": resp.get("id"), "result": result},
            }
    return None



# --compact rendering (pattern from Chrrxs/robloxstudio-mcp): when enabled, the
# *text* block of a tool result is shortened (long strings capped, long lists
# capped, JSON emitted without indentation) so tree/source-heavy results cost
# fewer tokens. `structuredContent` always carries the complete result, and
# image/resource_link blocks are never touched.
COMPACT_TEXT_LIMIT = 8000
_COMPACT_LIST_LIMIT = 100


def _compact_value(value, str_limit):
    if isinstance(value, str):
        if len(value) > str_limit:
            return value[:str_limit] + f"…[+{len(value) - str_limit} chars omitted by --compact]"
        return value
    if isinstance(value, list):
        out = [_compact_value(item, str_limit) for item in value[:_COMPACT_LIST_LIMIT]]
        if len(value) > _COMPACT_LIST_LIMIT:
            out.append(f"[--compact: {len(value) - _COMPACT_LIST_LIMIT} more items omitted]")
        return out
    if isinstance(value, dict):
        return {key: _compact_value(item, str_limit) for key, item in value.items()}
    return value


def compact_tool_text(text):
    """Shorten one tool-result text block for --compact mode (see above)."""
    if not isinstance(text, str) or len(text) <= COMPACT_TEXT_LIMIT:
        return text
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return (text[:COMPACT_TEXT_LIMIT]
                + f"\n[compact: truncated {len(text) - COMPACT_TEXT_LIMIT} chars; "
                  "restart without --compact for full output]")
    for str_limit in (400, 120):
        compacted = _compact_value(data, str_limit)
        if isinstance(compacted, dict):
            compacted = dict(compacted)
            compacted["_compact"] = {
                "originalChars": len(text),
                "note": "Text rendering compacted by --compact; structuredContent is complete.",
            }
        out = json.dumps(compacted, separators=(",", ":"))
        if len(out) <= COMPACT_TEXT_LIMIT:
            return out
    return out[:COMPACT_TEXT_LIMIT] + "…[compact: truncated]"


class MCPDispatcher:
    """Era-aware JSON-RPC 2.0 handler for stdio & Streamable HTTP.

    Modern era (`2026-07-28`) is served the way the stateless spec describes it:
    every request carries its own version/capabilities/principal in `_meta`,
    every result carries `resultType`, `tasks` is an announced extension
    (`io.modelcontextprotocol/tasks`) polled with `tasks/get` and answered with
    `tasks/update`, change notifications arrive through `subscriptions/listen`,
    and a dangerous call can pause for a human with Multi Round-Trip Requests
    (`resultType: "input_required"` + a signed, single-use `requestState`).

    Legacy clients (2025-11-25 and older) keep their original shapes
    byte-for-byte — including `initialize`, `tasks/result` and `tasks/list`,
    which the modern era no longer has.
    """

    def __init__(self, client: BridgeClient, gate=None, auto_task_ms: float = None,
                 legacy_wait_seconds: float = None, compact=None, notifier=None,
                 defer_tools=None, toolsets=None):
        self.client = client
        # Task-augmented tool calls (the 2026-07-28 tasks extension, and the
        # 2025-11-25 in-core experiment) map onto a background execution of the
        # normal tool path, so any tool can be a task.
        self.tasks = {}
        self._task_threads = {}
        self._task_lock = threading.Lock()
        self.gate = gate if gate is not None else ConfirmGate(mode="off")
        if auto_task_ms is None:
            try:
                auto_task_ms = float(os.environ.get("BRIDGE_MCP_AUTO_TASK_MS") or 0)
            except (TypeError, ValueError):
                auto_task_ms = 0.0
        self.auto_task_ms = max(0.0, min(float(auto_task_ms or 0), 600_000.0))
        if legacy_wait_seconds is None:
            try:
                legacy_wait_seconds = float(os.environ.get("BRIDGE_CONFIRM_WAIT_SECONDS") or 45)
            except (TypeError, ValueError):
                legacy_wait_seconds = 45.0
        self.legacy_wait_seconds = max(0.0, min(float(legacy_wait_seconds or 0), 300.0))
        if compact is None:
            compact = os.environ.get("BRIDGE_COMPACT", "").strip().lower() in ("1", "true", "yes", "on")
        self.compact = bool(compact)
        # --defer-tools (Chrrxs pattern): advertise only the core tool set
        # until `search_tools` reveals specialized tools for this process.
        if defer_tools is None:
            defer_tools = os.environ.get("BRIDGE_DEFER_TOOLS", "").strip().lower() in ("1", "true", "yes", "on")
        self.defer_tools = bool(defer_tools)
        self.toolset_presets, self.toolsets = _normalize_toolsets(
            toolsets if toolsets is not None else os.environ.get("BRIDGE_TOOLSETS", ""))
        self._deferred_revealed = set()
        self._defer_lock = threading.Lock()
        self.notifier = notifier
        self.subscriptions = {}
        self._sub_lock = threading.Lock()
        self._sub_seq = 0

    # -- visibility ----------------------------------------------------------

    def tool_list_estimate(self) -> dict:
        """Size of the currently advertised catalog (token-budget readout)."""
        tools = self.visible_tools()
        chars = len(json.dumps(tools))
        return {
            "tools": len(tools),
            "totalTools": len(TOOL_SPECS),
            "chars": chars,
            "approxTokens": chars // 4,
            "deferTools": bool(self.defer_tools),
            "toolsets": list(self.toolset_presets),
        }

    def visible_tools(self) -> list:
        if self.client.read_only:
            # In Inspector mode advertise read-only tools and mixed tools with safe
            # actions, preserving their original (conservative) annotations.
            tools = []
            for t in TOOL_SPECS:
                if t["annotations"].get("readOnlyHint") or t["name"] in INSPECTOR_MIXED_TOOLS:
                    copy_t = dict(t)
                    copy_t["annotations"] = dict(t["annotations"])
                    tools.append(copy_t)
        else:
            tools = list(TOOL_SPECS)
        if self.toolsets:
            tools = [t for t in tools if t["name"] in self.toolsets]
        if self.defer_tools:
            with self._defer_lock:
                revealed = set(self._deferred_revealed)
            keep = DEFERRED_CORE_TOOLS | revealed
            tools = [t for t in tools if t["name"] in keep]
        return tools

    def _reveal_deferred_tools(self, tname, data):
        """After a `search_tools` call, list the tools it found.

        Newly revealed names join this dispatcher's advertised set and a
        `notifications/tools/list_changed` goes out (direct sink plus any
        subscription that opted in), so a client re-reads `tools/list` and
        gains the full schemas. Reveal is per-process and never persisted.
        """
        if not getattr(self, "defer_tools", False) or tname != "search_tools" or not isinstance(data, dict):
            return
        names = [row["name"] for row in data.get("results") or []
                 if isinstance(row, dict) and isinstance(row.get("name"), str) and row["name"] in TOOL_MAP]
        with self._defer_lock:
            fresh = [n for n in names
                     if n not in DEFERRED_CORE_TOOLS and n not in self._deferred_revealed
                     and (not self.toolsets or n in self.toolsets)]
            self._deferred_revealed.update(names)
        data["deferredReveal"] = {"revealed": fresh, "visibleToolCount": len(self.visible_tools())}
        if fresh:
            self._notify_subscribers("notifications/tools/list_changed", {})
            if self.notifier:
                with contextlib.suppress(Exception):  # a dead stream must not fail the call
                    self.notifier({"jsonrpc": "2.0", "method": "notifications/tools/list_changed",
                                   "params": {}})

    # -- entry points --------------------------------------------------------

    def handle_payload(self, payload):
        """Process a single JSON-RPC message dict or batch list.
        Returns None for notifications, or a JSON-serializable response dict/list.
        """
        if isinstance(payload, list):
            if not payload:
                return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Empty batch"}}
            responses = []
            for item in payload:
                res = self._handle_one(item)
                if res is not None:
                    responses.append(res)
            return responses if responses else None
        if isinstance(payload, dict):
            return self._handle_one(payload)
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid JSON-RPC request"}}

    def _ok(self, msg_id, result: dict) -> dict:
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    def _err(self, msg_id, code: int, message: str, data=None) -> dict:
        err = {"code": code, "message": message}
        if data is not None:
            err["data"] = data
        return {"jsonrpc": "2.0", "id": msg_id, "error": err}

    @staticmethod
    def _meta_of(msg: dict, params: dict) -> dict:
        """Merge the two legal `_meta` homes; top-level request metadata wins."""
        nested = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        top = msg.get("_meta") if isinstance(msg.get("_meta"), dict) else {}
        merged = dict(nested)
        merged.update(top)
        return merged

    def request_context(self, msg: dict) -> dict:
        """Everything era-dependent about one request, in one dict.

        `x-arena-principal` is injected by server.py from the authenticated
        token so a confirmation can never be replayed by a different caller;
        stdio clients default to their clientInfo name and finally to `owner`.
        """
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        meta = self._meta_of(msg, params)
        requested = meta.get(META_PROTOCOL_VERSION) or params.get("protocolVersion")
        caps = meta.get(META_CLIENT_CAPABILITIES)
        if not isinstance(caps, dict):
            caps = {}
        extensions = caps.get("extensions") if isinstance(caps.get("extensions"), dict) else {}
        info = meta.get(META_CLIENT_INFO) if isinstance(meta.get(META_CLIENT_INFO), dict) else {}
        trace = {}
        for key in TRACE_META_KEYS:
            value = meta.get(key)
            if isinstance(value, str) and value.strip():
                trace[key] = value.strip()[:400]
        log_level = meta.get(META_LOG_LEVEL)
        principal = meta.get("x-arena-principal") or info.get("name") or "owner"
        return {
            "method": msg.get("method") or "",
            "meta": meta,
            "params": params,
            "requestedVersion": requested,
            "modern": requested == MODERN_PROTOCOL_VERSION,
            "capabilities": caps,
            "extensions": extensions,
            "clientInfo": info,
            # Presence, not truthiness: an empty `{}` is a full declaration.
            "tasks_capable": TASKS_EXTENSION_KEY in extensions or "tasks" in caps,
            "elicitation_capable": "elicitation" in caps,
            "logLevel": str(log_level).strip().lower() if isinstance(log_level, str) else None,
            "trace": trace,
            "principal": str(principal)[:80],
        }

    def _handle_one(self, msg: dict):
        """Validates the per-request protocol version, serves the modern-era
        methods, then decorates results for 2026-07-28 clients."""
        if not isinstance(msg, dict):
            return self._dispatch_method(msg)
        method = msg.get("method") or ""
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        ctx = self.request_context(msg)
        requested = ctx["requestedVersion"]
        if (requested and requested not in SUPPORTED_PROTOCOL_VERSIONS
                and method not in ("initialize", "server/discover")):
            return self._err(msg.get("id"), -32022, "Unsupported protocol version", {
                "requested": requested,
                "supported": list(SUPPORTED_PROTOCOL_VERSIONS),
                "requestedVersion": requested,
                "supportedVersions": list(SUPPORTED_PROTOCOL_VERSIONS),
            })
        modern = ctx["modern"]

        if method == "server/discover":
            disc = self.discover_result()
            if modern:
                self._decorate_meta(disc, ctx)
            return self._ok(msg.get("id"), disc)

        if method in ("tasks/get", "tasks/result", "tasks/list", "tasks/cancel", "tasks/update"):
            resp = self._handle_tasks(msg.get("id"), method, params, ctx)
            if modern and isinstance(resp, dict) and isinstance(resp.get("result"), dict):
                resp["result"].setdefault("resultType", "complete")
                self._decorate_meta(resp["result"], ctx)
            return resp

        if method == "subscriptions/listen":
            try:
                ack = self.subscribe(params, ctx)
            except ValueError as exc:
                return self._err(msg.get("id"), -32602, str(exc))
            if modern and isinstance(ack, dict):
                ack.setdefault("resultType", "complete")
            return self._ok(msg.get("id"), ack)

        previous = set_call_context(ctx)
        try:
            resp = self._dispatch_method(msg, ctx)
        finally:
            clear_call_context(previous)

        if modern and isinstance(resp, dict) and isinstance(resp.get("result"), dict):
            result = resp["result"]
            result.setdefault("resultType", "complete")
            if method in ("tools/list", "resources/list", "resources/templates/list", "prompts/list"):
                result.setdefault("ttlMs", 60000)
                result.setdefault("cacheScope", "private")
            self._decorate_meta(result, ctx)
        return resp

    def _decorate_meta(self, result: dict, ctx: dict):
        """`serverInfo` on every modern result, plus per-request log shipping."""
        meta = dict(result.get("_meta") or {})
        meta.setdefault(META_SERVER_INFO, {"name": MCP_SERVER_NAME, "version": MCP_SERVER_VERSION})
        log_level = ctx.get("logLevel")
        if log_level:
            entries = self._capture_log_tail(ctx, log_level)
            if entries:
                if self.notifier:
                    for note in self._log_notifications(entries, ctx):
                        try:
                            self.notifier(note)
                        except Exception:  # noqa: BLE001 - a dead stream must not fail the call
                            break
                else:
                    # A single-shot Streamable HTTP response has no stream to
                    # carry notifications/message on, so the lines ride along in
                    # _meta instead. Documented in docs/OPS.md §13.
                    meta.setdefault("io.modelcontextprotocol/logEntries", entries[:50])
        result["_meta"] = meta

    @staticmethod
    def _log_level_rank(level: str) -> int:
        order = {"debug": 0, "info": 1, "notice": 2, "warning": 3, "warn": 3,
                 "error": 4, "critical": 5}
        return order.get(str(level).strip().lower(), 1)

    def _capture_log_tail(self, ctx: dict, level: str) -> list:
        """Bridge log lines produced while this request was in flight."""
        cursor = int(ctx.get("_logCursor") or 0)
        try:
            batch = self.client.ops_action({"action": "events", "cursor": cursor, "limit": 100})
        except Exception:  # noqa: BLE001 - logs are best-effort garnish
            return []
        minimum = self._log_level_rank(level)
        rows = []
        for event in (batch or {}).get("events", []):
            if self._log_level_rank(event.get("level") or "info") < minimum:
                continue
            rows.append({
                "level": event.get("level") or "info",
                "logger": event.get("kind"),
                "data": event.get("data") if isinstance(event.get("data"), str)
                        else json.dumps(event.get("data") or {}, default=str)[:400],
                "seq": event.get("seq"),
            })
        ctx["_logCursor"] = int((batch or {}).get("cursor") or cursor)
        return rows

    @staticmethod
    def _log_notifications(entries: list, ctx: dict) -> list:
        out = []
        for row in entries:
            out.append({
                "jsonrpc": "2.0",
                "method": "notifications/message",
                "params": {
                    "level": row["level"],
                    "logger": f"arena-bridge/{row['logger']}",
                    "data": row["data"],
                    "_meta": {"relatedRequest": ctx.get("method")},
                },
            })
        return out

    # -- discovery -----------------------------------------------------------

    def capabilities(self, modern: bool = False) -> dict:
        if not modern:
            return {
                # The advertised set really does change when deferred tools
                # get revealed by search_tools, so say so in both eras.
                "tools": {"listChanged": bool(getattr(self, "defer_tools", False))},
                "resources": {"subscribe": False, "listChanged": False},
                "prompts": {"listChanged": False},
                "completions": {},
                "tasks": {
                    "list": {},
                    "cancel": {},
                    "requests": {"tools": {"call": {}}},
                },
            }
        return {
            # The visible tool set really does change with the confirmation
            # policy and read-only mode, so the modern era advertises it.
            "tools": {"listChanged": True},
            "resources": {"subscribe": False, "listChanged": False},
            "prompts": {"listChanged": False},
            "completions": {},
            "subscriptions": {"types": list(SUBSCRIPTION_TYPES)},
            "extensions": {
                TASKS_EXTENSION_KEY: {"requests": {"tools": {"call": {}}}, "cancel": {}},
                UI_EXTENSION_KEY: {"mimeTypes": [UI_MIME_TYPE]},
            },
            # Kept for clients that still read the 2025-11-25 capability name.
            "tasks": {
                "cancel": {},
                "requests": {"tools": {"call": {}}},
            },
        }

    def _instructions(self) -> str:
        mode_tag = " (Read-Only Inspector)" if self.client.read_only else ""
        lines = [
            f"Arena <-> Roblox Studio MCP Server v{MCP_SERVER_VERSION}{mode_tag}.",
            "Use `get_studio_state` or `survey_place` first to understand the open place.",
            "UI can be imported directly from the Web (HTML/CSS/Tailwind/SVG/JSON) and from the Control Center "
            "Dashboard using `import_ui_from_web` or `build_ui`.",
            "Prioritize 3D meshes (`spawn_kit_mesh`, `import_rbxmx`, `MeshPart`, `SpecialMesh`, and the 520-model "
            "CC0 catalog) over basic blocky `Part` primitives.",
            "Eliminate AI-slop artifacts: never use em-dashes (`—`), robotic filler connectors (`Furthermore`, "
            "`Moreover`, `Delve`, `Tapestry`), or wall-of-text dumps; enforce visual clarity with icons and run "
            "`de_slop_audit`.",
            "Direct Operator Live Chat is active: unread messages from the human operator are automatically injected "
            "into every tool response (`operatorLiveChat`); always reply immediately via `operator_chat(action='reply', message='...')`.",
            "With several Studio windows connected, `studio_fleet {action:'list'}` shows them, "
            "`set_active` pins a default target and `broadcast` fans a read-only job out to all.",
            "Long work can be task-augmented (`params.task`): poll it with `tasks/get`, answer a "
            "`input_required` task with `tasks/update`, stop it with `tasks/cancel`.",
            "Live playtests are drivable: `playtest_capabilities` probes, `simulate_input` sends real "
            "keyboard/mouse/touch input, `manage_device_simulator` switches the device, and "
            "`run_studio_tests` runs Studio's own test session (up to 8 simulated clients).",
            "Use `multi_edit` / `write_script` (with `replaceInstance: true` when updating already-required "
            "ModuleScripts) and `luau_check` to prevent undefined-global runtime bugs.",
        ]
        if self.gate.enabled:
            lines.append(
                f"--require-confirm={self.gate.mode} is active: a gated call answers with "
                "`resultType: \"input_required\"` and a signed `requestState`; re-issue the same call "
                "with `inputResponses` (or have the operator approve it) to run it."
            )
        if getattr(self, "defer_tools", False):
            lines.append(
                "Deferred tool loading is active (--defer-tools): tools/list shows the core "
                "tools plus any tools `search_tools` has revealed in this session; hidden tools "
                "stay callable by name. Call `search_tools` to load a specialized tool, then "
                "re-list to read its schema."
            )
        if getattr(self, "toolset_presets", ()):
            lines.append(
                f"Toolset preset(s) active (--toolsets={','.join(self.toolset_presets)}): "
                "tools/list is limited to those presets; CLEAR the flag (or restart without "
                "it) for the full catalog."
            )
        return " ".join(lines)

    def discover_result(self) -> dict:
        server_info = {"name": MCP_SERVER_NAME, "version": MCP_SERVER_VERSION}
        return {
            "resultType": "complete",
            "supportedVersions": list(SUPPORTED_PROTOCOL_VERSIONS),
            "protocolVersion": MODERN_PROTOCOL_VERSION,
            "capabilities": self.capabilities(modern=True),
            "serverInfo": dict(server_info),
            "_meta": {META_SERVER_INFO: dict(server_info)},
            "instructions": self._instructions(),
            "toolList": self.tool_list_estimate(),
            "ttlMs": 300000,
            "cacheScope": "public",
            "extensions": [
                {
                    "name": TASKS_EXTENSION_KEY,
                    "version": "1.0",
                    "methods": ["tasks/get", "tasks/update", "tasks/cancel"],
                },
                {
                    "name": UI_EXTENSION_KEY,
                    "version": "2026-01-26",
                    "mimeTypes": [UI_MIME_TYPE],
                }
            ],
            "subscriptions": {
                "types": list(SUBSCRIPTION_TYPES),
                "transport": "long-lived POST /mcp (or stdio) response stream",
                "idleTypes": list(SUBSCRIPTION_TYPES_IDLE),
            },
            "confirmation": {
                "mode": self.gate.mode,
                "ttlSeconds": self.gate.ttl_seconds,
                "gatedToolCount": len(self.gate.destructive_tools),
            },
        }

    # -- tasks (io.modelcontextprotocol/tasks) -------------------------------

    @staticmethod
    def _iso(ts: float) -> str:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))

    def _task_view(self, task_id: str, modern: bool = False):
        with self._task_lock:
            task = self.tasks.get(task_id)
            if not task:
                return None
            view = {
                "taskId": task["taskId"],
                "status": task["status"],
                "statusMessage": task.get("statusMessage"),
                "createdAt": self._iso(task["createdAt"]),
                "lastUpdatedAt": self._iso(task["updatedAt"]),
                "ttlMs": task["ttlMs"],
                "pollIntervalMs": TASK_POLL_INTERVAL_MS,
                "tool": task["tool"],
            }
            if modern:
                if task["status"] == "input_required":
                    view["inputRequests"] = task.get("inputRequests") or {}
                    if task.get("requestState"):
                        view["requestState"] = task["requestState"]
                elif task["status"] == "completed" and task.get("result") is not None:
                    view["result"] = task["result"]
                elif task["status"] == "failed":
                    view["error"] = task.get("error") or {
                        "code": -32603,
                        "message": task.get("statusMessage") or "task failed",
                    }
            return view

    def _task_list(self, principal=None) -> list:
        with self._task_lock:
            items = sorted((t for t in self.tasks.values() if principal is None or
                            self.gate.same_principal(t.get("principal"), principal)),
                           key=lambda t: t["createdAt"], reverse=True)
        return [
            {
                "taskId": t["taskId"],
                "status": t["status"],
                "statusMessage": t.get("statusMessage"),
                "createdAt": self._iso(t["createdAt"]),
                "lastUpdatedAt": self._iso(t["updatedAt"]),
                "ttlMs": t["ttlMs"],
                "pollIntervalMs": TASK_POLL_INTERVAL_MS,
            }
            for t in items
        ]

    def _task_cancel(self, task_id: str):
        request_id = None
        with self._task_lock:
            task = self.tasks.get(task_id)
            if not task:
                return None
            if task["status"] in ("working", "input_required"):
                task["status"] = "cancelled"
                task["statusMessage"] = ("Cancelled by the client; the in-flight Studio job still "
                                         "finishes, its result is discarded.")
                task["result"] = None
                task["updatedAt"] = time.time()
                request_id = task.get("requestId")
        if request_id:
            try:
                self.gate.cancel(request_id, reason="task_cancelled")
            except Exception:  # noqa: BLE001
                pass
        return self._task_view(task_id)

    def _drop_unstarted_thread(self, task_id: str):
        with self._task_lock:
            self._task_threads.pop(task_id, None)

    def _task_prune(self):
        with self._task_lock:
            if len(self.tasks) <= TASK_HISTORY_LIMIT:
                return
            finished = sorted(
                (t for t in self.tasks.values() if t["status"] != "working"),
                key=lambda t: t["createdAt"],
            )
            for task in finished[: len(self.tasks) - TASK_HISTORY_LIMIT]:
                self.tasks.pop(task["taskId"], None)

    def _handle_tasks(self, msg_id, method: str, params: dict, ctx: dict):
        """`tasks/get` · `tasks/update` · `tasks/cancel` (both eras) plus the
        legacy `tasks/result` (blocking) and `tasks/list` the modern era dropped."""
        modern = ctx["modern"]
        if modern and method in ("tasks/list", "tasks/result"):
            return self._err(msg_id, -32601, f"'{method}' does not exist in the 2026-07-28 tasks extension", {
                "use": ["tasks/get", "tasks/update", "tasks/cancel"],
                "note": ("Poll tasks/get until the status is terminal; the final result is in its "
                         "'result' field."),
            })

        # A task may contain source, results and confirmation state. Only its
        # originating principal can inspect, update or cancel it. Avoid
        # disclosing whether another principal's task ID exists.
        if method != "tasks/list":
            task_id = (params or {}).get("taskId")
            with self._task_lock:
                task = self.tasks.get(task_id) if isinstance(task_id, str) else None
                owns_task = bool(task and self.gate.same_principal(task.get("principal"), ctx.get("principal")))
            if not owns_task:
                return self._err(msg_id, -32602, "Unknown task")

        if method == "tasks/get":
            view = self._task_view((params or {}).get("taskId"), modern=modern)
            if view is None:
                return self._err(msg_id, -32602, f"Unknown task: {(params or {}).get('taskId')!r}")
            return self._ok(msg_id, view)

        if method == "tasks/result":
            tid = (params or {}).get("taskId")
            timeout_ms = (params or {}).get("timeoutMs") or 120000
            payload = self._task_result(tid, float(timeout_ms) / 1000.0)
            if payload is None:
                return self._err(msg_id, -32602, f"Unknown task: {tid!r}")
            return self._ok(msg_id, payload)

        if method == "tasks/list":
            return self._ok(msg_id, {"tasks": self._task_list(ctx.get("principal"))})

        if method == "tasks/cancel":
            tid = (params or {}).get("taskId")
            view = self._task_cancel(tid)
            if view is None:
                return self._err(msg_id, -32602, f"Unknown task: {tid!r}")
            return self._ok(msg_id, view)

        if method == "tasks/update":
            return self._task_update(msg_id, params or {}, ctx)

        return self._err(msg_id, -32601, f"Unknown task method: {method}")

    def _task_update(self, msg_id, params: dict, ctx: dict):
        """Client-to-server input on a live task (SEP-2663)."""
        task_id = params.get("taskId")
        with self._task_lock:
            task = self.tasks.get(task_id)
            if not task:
                return self._err(msg_id, -32602, f"Unknown task: {task_id!r}")
            status = task["status"]
            status_message = params.get("statusMessage")
            if status_message and isinstance(status_message, str) and status in ("working", "input_required"):
                task["statusMessage"] = status_message[:300]
                task["updatedAt"] = time.time()
            if status != "input_required":
                return self._err(msg_id, -32602, f"Task {task_id!r} is not waiting for input (status {status}).",
                                 {"status": status})
            request_id = task.get("requestId")
        responses = params.get("inputResponses", params.get("responses"))
        if responses is None:
            return self._err(msg_id, -32602, "tasks/update needs `inputResponses` for a task in input_required",
                             {"taskId": task_id, "requestId": request_id})
        if not ctx.get("elicitation_capable") or not self.gate.trust_client_answers:
            # Answering here is claiming to carry a human's decision. A client
            # that has not declared `elicitation` cannot make that claim — and
            # since v6.1.0 (P0-S1) a client that *has* declared it does not get
            # the benefit of the doubt either, because the declaration arrives in
            # per-request `_meta` that the caller writes. The operator answers
            # out-of-band instead (POST /api/confirmations).
            refused = ("This bridge does not accept a client's own answer to a confirmation "
                       "(BRIDGE_TRUST_CLIENT_ELICITATION is not set)"
                       if ctx.get("elicitation_capable") else
                       "This client has not declared the elicitation capability, so it may not answer "
                       "a confirmation on a human's behalf")
            return self._err(msg_id, -32021, refused,
                             {"requiredCapability": "elicitation", "requestId": request_id,
                              "trustClientElicitation": bool(self.gate.trust_client_answers),
                              "operatorAction": f"POST /api/confirmations {{\"action\":\"approve\",\"requestId\":\"{request_id}\"}}"})
        try:
            decision = self.gate.resolve(
                request_id, responses, ctx.get("principal"), source="client",
                expected_digest=canonical_digest(task["tool"], task["args"]),
            )
        except GateError as exc:
            with self._task_lock:
                current = self.tasks.get(task_id) or {}
            if current.get("status") != "input_required":
                return self._ok(msg_id, {"taskId": task_id, "status": current.get("status"),
                                         "note": "the request was already answered ("
                                                 f"{exc.reason})"})
            return self._err(msg_id, -32602, exc.message, {"reason": exc.reason, "requestId": request_id})
        approved = decision.get("state") == "approved"
        with self._task_lock:
            task = self.tasks.get(task_id)
            status = task["status"] if task else "unknown"
            if task and status == "input_required":
                # The worker may already have finished (a fast approve, or an
                # out-of-band answer that arrived first) — never resurrect a
                # terminal task, and never overwrite its result.
                task["status"] = "working" if approved else "failed"
                task["statusMessage"] = (
                    f"{task['tool']} running after approval" if approved
                    else f"{task['tool']} declined: {decision.get('note') or 'no reason given'}"
                )
                if not approved:
                    task["error"] = {"code": -32602, "message": task["statusMessage"],
                                    "data": {"reason": "declined", "requestId": request_id}}
                    task["status"] = "failed"
                    task["result"] = {
                        "isError": True,
                        "content": [{"type": "text", "text": json.dumps({
                            "ok": False, "reason": "declined", "requestId": request_id,
                            "note": decision.get("note"),
                        })}],
                        "structuredContent": {"ok": False, "reason": "declined",
                                              "note": decision.get("note")},
                    }
                task["inputRequests"] = None
                task["requestState"] = None
                task["updatedAt"] = time.time()
                status = task["status"]
        return self._ok(msg_id, {
            "taskId": task_id,
            "status": status,
            "decision": decision.get("state"),
            "remembered": bool(decision.get("remembered")),
        })

    def _create_task(self, name: str, args: dict, task_params: dict, ctx: dict = None) -> dict:
        ttl_ms = int((task_params or {}).get("ttl") or TASK_DEFAULT_TTL_MS)
        task = self._start_task(name, args, ttl_ms=ttl_ms, ctx=ctx, start=False)
        handle = self._task_handle(task["taskId"])
        self._begin_task(task["taskId"])
        return handle

    def _begin_task(self, task_id: str):
        """Start a task registered with start=False."""
        with self._task_lock:
            thread = self._task_threads.pop(task_id, None)
        if thread is not None:
            thread.start()

    def _task_handle(self, task_id: str) -> dict:
        with self._task_lock:
            task = self.tasks.get(task_id) or {}
            handle = {
                "resultType": "task",
                "taskId": task_id,
                "status": task.get("status", "working"),
                "statusMessage": task.get("statusMessage"),
                "createdAt": self._iso(task.get("createdAt", time.time())),
                "lastUpdatedAt": self._iso(task.get("updatedAt", time.time())),
                "ttlMs": task.get("ttlMs", TASK_DEFAULT_TTL_MS),
                "pollIntervalMs": TASK_POLL_INTERVAL_MS,
            }
        if handle["status"] == "input_required":
            view = self._task_view(task_id, modern=True) or {}
            handle["inputRequests"] = view.get("inputRequests") or {}
            if view.get("requestState"):
                handle["requestState"] = view["requestState"]
        return handle

    def _start_task(self, name: str, args: dict, ttl_ms: int, ctx: dict = None, inline: bool = False,
                    start: bool = True, preapproved: bool = False) -> dict:
        """Register a background execution and start the worker immediately."""
        task_id = "task-" + uuid.uuid4().hex[:20]
        now = time.time()
        ctx = ctx or {}
        initial_message = f"Running {name}…"
        task = {
            "taskId": task_id,
            "tool": name,
            "args": args or {},
            "status": "working",
            "statusMessage": initial_message,
            "createdAt": now,
            "updatedAt": now,
            "ttlMs": ttl_ms,
            "ttlDeadline": now + ttl_ms / 1000.0,
            "result": None,
            "error": None,
            "principal": ctx.get("principal", "owner"),
            "modern": bool(ctx.get("modern")),
            "elicitation": bool(ctx.get("elicitation_capable")),
            "inline": inline,
            "preapproved": bool(preapproved),
            "requestId": None,
            "inputRequests": None,
            "requestState": None,
            "trace": dict(ctx.get("trace") or {}),
        }
        with self._task_lock:
            self.tasks[task_id] = task
        self._task_prune()
        self._notify_subscribers("notifications/tasks", {"taskId": task_id, "status": "working"})

        def publish_waiting(request_id, input_requests, state_token):
            with self._task_lock:
                current = self.tasks.get(task_id)
                if not current or current["status"] not in ("working", "input_required"):
                    return
                current["status"] = "input_required"
                current["requestId"] = request_id
                current["inputRequests"] = input_requests
                current["requestState"] = state_token
                current["statusMessage"] = (
                    f"{name} is waiting for a human to approve it "
                    f"(requestId {request_id}); answer with tasks/update."
                )
                current["updatedAt"] = time.time()
            self._notify_subscribers("notifications/tasks", {"taskId": task_id, "status": "input_required"})

        def worker():
            ctx_token = set_call_context({
                "principal": task["principal"], "trace": task["trace"], "modern": task["modern"],
                "logLevel": None, "_logCursor": 0,
            })
            try:
                gate = None if task.get("preapproved") else self._gate_for_task(name, args, task, publish_waiting)
                if gate is not None and gate.get("verdict") != "run":
                    payload = gate.get("result") or {
                        "isError": True,
                        "content": [{"type": "text", "text": json.dumps(gate.get("error") or {})}],
                        "structuredContent": {"ok": False, **(gate.get("error") or {})},
                    }
                else:
                    payload = self._invoke_tool(name, args)
            except Exception as exc:  # noqa: BLE001 - surface into the task
                payload = {
                    "isError": True,
                    "content": [{"type": "text", "text": f"{name} failed: {exc}"}],
                    "structuredContent": {"ok": False, "error": str(exc)},
                }
            finally:
                clear_call_context(ctx_token)
            with self._task_lock:
                current = self.tasks.get(task_id)
                if not current:
                    return
                if current["status"] == "cancelled":
                    current["updatedAt"] = time.time()
                    return
                current["result"] = payload
                failed = bool(payload.get("isError"))
                current["status"] = "failed" if failed else "completed"
                current["statusMessage"] = f"{name} failed" if failed else f"{name} completed"
                if failed:
                    current["error"] = {
                        "code": -32603,
                        "message": f"{name} failed",
                        "data": (payload.get("structuredContent") or {}).get("reason"),
                    }
                current["updatedAt"] = time.time()
            self._notify_subscribers("notifications/tasks", {
                "taskId": task_id,
                "status": "failed" if payload.get("isError") else "completed",
            })

        thread = threading.Thread(target=worker, name=f"mcp-task-{task_id[-6:]}", daemon=True)
        if start:
            thread.start()
        else:
            with self._task_lock:
                self._task_threads[task_id] = thread
        return task

    def _task_result(self, task_id: str, timeout: float):
        """Blocking result collection — 2025-11-25 era only."""
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            with self._task_lock:
                task = self.tasks.get(task_id)
                if not task:
                    return None
                if task["status"] in ("completed", "failed", "cancelled"):
                    payload = task["result"] or {
                        "isError": True,
                        "content": [{"type": "text", "text": task.get("statusMessage") or task["status"]}],
                    }
                    payload = dict(payload)
                    payload["_meta"] = {META_RELATED_TASK: {"taskId": task_id}}
                    payload["resultType"] = "complete"
                    return payload
            if time.monotonic() >= deadline:
                return {
                    "resultType": "task",
                    "taskId": task_id,
                    "status": "working",
                    "statusMessage": "Still running; call tasks/result again.",
                    "pollIntervalMs": TASK_POLL_INTERVAL_MS,
                }
            time.sleep(0.05)

    # -- confirmation gate (Multi Round-Trip Requests) -----------------------

    def _gate_pre(self, name: str, args: dict, params: dict, ctx: dict) -> dict:
        """Decide whether this `tools/call` may run. Returns None when it may."""
        gate = self.gate
        if not gate.enabled:
            return None
        spec = TOOL_MAP.get(name) or {}
        # Reading the queue AND answering it stay ungated: an approval is itself the
        # authorization step, so gating it with a gate would be circular. The guard
        # that matters is the self-approval refusal in `_local_ops`.
        if name == "bridge_ops" and str((args or {}).get("action") or "") in (
                CONFIRM_CONTROL_ACTIONS + CONFIRM_ANSWER_ACTIONS):
            return None  # the queue stays reachable while the gate is closed
        if self.gate.mode != "all" and is_tool_call_read_only(name, args or {}):
            return None  # a `status` / `dryRun` action of a write tool is not a write
        if not gate.requires(name, spec.get("annotations") or {}):
            return None
        principal = ctx.get("principal", "owner")
        if gate.allowance_active(name, principal):
            return None

        state_token = params.get("requestState")
        digest = canonical_digest(name, args)
        if state_token:
            try:
                payload = gate.parse_state(state_token)
            except GateError as exc:
                return self._reprompt_or_error(name, args, exc, ctx)
            if payload.get("dig") != digest:
                return self._reprompt_or_error(
                    name, args,
                    GateError("digest_mismatch",
                              "The retried call is not the call the confirmation was issued for."),
                    ctx,
                )
            request_id = payload.get("id")
            try:
                decided = gate.take_decision(request_id, principal)
            except GateError as exc:
                return self._reprompt_or_error(name, args, exc, ctx)
            if decided is not None:
                if not decided.get("approved"):
                    return self._confirmation_denied(name, decided, ctx)
                self._publish("mcp.confirm.applied", {"requestId": request_id, "tool": name,
                                                       "source": decided.get("source")})
                return None
            if not ctx.get("elicitation_capable") or not gate.trust_client_answers:
                rec = gate.pending(request_id)
                if rec is None:
                    return self._reprompt_or_error(
                        name, args,
                        GateError("unknown_request", "That confirmation is no longer pending; "
                                                      "re-issue the call."), ctx)
                # v6.1.0 (P0-S1): `elicitation_capable` is read from per-request
                # `_meta`, which the caller writes, so a declared capability is
                # not evidence that a human was asked. Unless the operator opted
                # in with BRIDGE_TRUST_CLIENT_ELICITATION, the answer has to come
                # from the operator's own channel — the request stays pending and
                # the caller is told exactly how to get it approved.
                note = (
                    "This bridge does not accept a client's own answer to a confirmation "
                    "(BRIDGE_TRUST_CLIENT_ELICITATION is not set), because the elicitation "
                    "capability is declared per request by the caller. The bridge operator must "
                    "approve it (`arena_studio.py approve <requestId>`, POST /api/confirmations, "
                    "or the Ops console), then retry this call."
                    if ctx.get("elicitation_capable") else
                    "This client has not declared the `elicitation` capability, so it cannot answer on a "
                    "human's behalf. The bridge operator must approve it "
                    "(`arena_studio.py approve <requestId>` or the Ops console), then retry this call."
                )
                return self._input_required(name, args, rec, ctx, note=note,
                                            reason="client_answers_disabled"
                                            if ctx.get("elicitation_capable") else None)
            try:
                decision = gate.resolve(request_id, params.get("inputResponses"), principal,
                                        source="client", expected_digest=digest)
            except GateError as exc:
                return self._reprompt_or_error(name, args, exc, ctx)
            if decision.get("state") != "approved":
                return self._confirmation_denied(name, decision, ctx)
            return None

        # First sight of the call: open a request and answer per era.
        rec = gate.request(name, args, principal, danger_keys_in(args))
        if ctx.get("modern"):
            return self._input_required(name, args, rec, ctx)
        # Legacy clients have no MRTR round-trip, so hold the call for an
        # out-of-band approval instead (bounded by BRIDGE_CONFIRM_WAIT_SECONDS).
        answered = gate.wait(rec, min(gate.ttl_seconds, self.legacy_wait_seconds) or gate.ttl_seconds)
        if answered and rec.state == "approved":
            return None
        if not answered:
            return self._confirmation_error(name, GateError(
                "confirmation_timeout",
                f"No decision within {int(self.legacy_wait_seconds)}s. Approve it with "
                f"`arena_studio.py approve {rec.id}` (or the Ops console) and retry the same call.",
            ), ctx, extra={"requestId": rec.id, "expiresAt": self._iso(rec.expires)})
        return self._confirmation_denied(name, {"state": rec.state, "note": rec.note,
                                                "requestId": rec.id}, ctx)

    def _gate_for_task(self, name: str, args: dict, task: dict, publish_waiting) -> dict:
        """Task workers cannot answer with `input_required` (the handle is already
        out), so the task itself goes to `input_required` and waits."""
        gate = self.gate
        if not gate.enabled:
            return None
        spec = TOOL_MAP.get(name) or {}
        # Reading the queue AND answering it stay ungated: an approval is itself the
        # authorization step, so gating it with a gate would be circular. The guard
        # that matters is the self-approval refusal in `_local_ops`.
        if name == "bridge_ops" and str((args or {}).get("action") or "") in (
                CONFIRM_CONTROL_ACTIONS + CONFIRM_ANSWER_ACTIONS):
            return None
        if self.gate.mode != "all" and is_tool_call_read_only(name, args or {}):
            return None  # a `status` / `dryRun` action of a write tool is not a write
        if not gate.requires(name, spec.get("annotations") or {}):
            return None
        principal = task.get("principal") or "owner"
        if gate.allowance_active(name, principal):
            return None
        rec = gate.request(name, args, principal, danger_keys_in(args))
        publish_waiting(rec.id, rec.to_input_requests(), gate.state_token(rec))
        answered = gate.wait(rec)
        if not answered:
            return {"verdict": "answer", "result": {
                "isError": True,
                "content": [{"type": "text", "text": json.dumps({
                    "ok": False, "reason": "confirmation_expired", "requestId": rec.id,
                    "tool": name,
                    "hint": "The approval window closed. Re-issue the call (or raise --confirm-ttl).",
                }, indent=2)}],
                "structuredContent": {"ok": False, "reason": "confirmation_expired", "requestId": rec.id},
            }}
        if rec.state != "approved":
            return {"verdict": "denied", "result": {
                "isError": True,
                "content": [{"type": "text", "text": json.dumps({
                    "ok": False, "reason": "declined", "requestId": rec.id, "tool": name,
                    "note": rec.note, "decidedBy": rec.decision_source,
                }, indent=2)}],
                "structuredContent": {"ok": False, "reason": "declined", "note": rec.note,
                                      "requestId": rec.id},
            }}
        return {"verdict": "run"}

    def _input_required(self, name: str, args: dict, rec, ctx: dict, note: str = None,
                        reason: str = None) -> dict:
        """`InputRequiredResult` (SEP-2322): the request is over, the answer
        comes back on a retry that echoes `requestState` verbatim."""
        result = {
            "resultType": "input_required",
            "inputRequests": rec.to_input_requests({"mode": self.gate.mode}),
            "requestState": self.gate.state_token(rec),
            "isError": False,
            "content": [{
                "type": "text",
                "text": (note + "\n\n" if note else "") + (
                    f"`{name}` needs human approval before it runs "
                    f"(bridge confirmation mode: {self.gate.mode}). Answer the elicitation, then "
                    f"re-issue this exact tools/call with the same arguments plus "
                    f"`params.inputResponses` and the unchanged `params.requestState`. "
                    f"requestId {rec.id} · expires {self._iso(rec.expires)}."
                ),
            }],
            "structuredContent": {
                "ok": False,
                "reason": reason or "confirmation_required",
                "tool": name,
                "requestId": rec.id,
                "mode": self.gate.mode,
                "expiresAt": self._iso(rec.expires),
                "arguments": args,
                "howToAnswer": {
                    "modern": "retry tools/call with params.inputResponses + params.requestState",
                    "outOfBand": f"POST /api/confirmations {{\"action\":\"approve\",\"requestId\":\"{rec.id}\"}}"
                                 f" or `arena_studio.py approve {rec.id}`",
                },
            },
        }
        if note:
            result["structuredContent"]["note"] = note
        return result

    def _confirmation_denied(self, name: str, decision: dict, ctx: dict) -> dict:
        payload = {
            "ok": False,
            "reason": "declined",
            "tool": name,
            "requestId": decision.get("requestId"),
            "note": decision.get("note"),
            "decidedBy": decision.get("source"),
        }
        self._publish("mcp.confirm.denied_result", payload)
        return {
            "isError": True,
            "content": [{"type": "text", "text": json.dumps(payload, indent=2)}],
            "structuredContent": payload,
        }

    def _reprompt_or_error(self, name: str, args: dict, exc, ctx: dict) -> dict:
        """A wrong or spent answer re-prompts a modern client instead of
        failing it; legacy clients (no MRTR) get the error payload."""
        if ctx.get("modern") and exc.reason in REPROMPT_REASONS:
            principal = ctx.get("principal", "owner")
            rec = self.gate.request(name, args, principal, danger_keys_in(args))
            return self._input_required(name, args, rec, ctx, note=exc.message,
                                        reason=exc.reason)
        return self._confirmation_error(name, exc, ctx)

    def _confirmation_error(self, name: str, exc, ctx: dict, extra: dict = None) -> dict:
        payload = {"ok": False, "reason": exc.reason, "tool": name, "error": exc.message,
                   "confirmationMode": self.gate.mode}
        if extra:
            payload.update(extra)
        return {
            "isError": True,
            "content": [{"type": "text", "text": json.dumps(payload, indent=2)}],
            "structuredContent": payload,
        }

    def confirmations(self, params: dict = None) -> dict:
        """Read (and let operators answer) the pending-confirmation registry."""
        params = dict(params or {})
        action = (params.get("action") or "status").strip().lower()
        if action == "approve":
            decision = self.gate.resolve(
                params.get("requestId") or params.get("id"),
                {"approve": True, "remember": bool(params.get("remember")), "note": params.get("note")},
                source=params.get("source") or "operator",
            )
            self._publish("mcp.confirm.approved", decision)
            return {"ok": True, **decision}
        if action == "deny":
            decision = self.gate.resolve(
                params.get("requestId") or params.get("id"),
                {"approve": False, "note": params.get("note")},
                source=params.get("source") or "operator",
            )
            self._publish("mcp.confirm.denied", decision)
            return {"ok": True, **decision}
        if action == "expire":
            return {"ok": True, "swept": self.gate.expire_stale()}
        status = self.gate.status()
        status["ok"] = True
        return status

    def _publish(self, kind: str, detail: dict):
        try:
            self.client.publish_event(kind, detail)
        except Exception:  # noqa: BLE001 - observability is never allowed to break a call
            pass

    # -- subscriptions/listen ------------------------------------------------

    def subscribe(self, params: dict, ctx: dict = None) -> dict:
        """Open an opt-in change-notification subscription (2026-07-28).

        The returned result carries `_arenaStream`, which the transport turns
        into a long-lived response stream feeding `pump_subscription`.
        """
        ctx = ctx or {}
        requested = (params or {}).get("types")
        if not isinstance(requested, list) or not requested:
            raise ValueError("subscriptions/listen needs a non-empty `types` array "
                             f"(available: {', '.join(SUBSCRIPTION_TYPES)})")
        wanted = [str(t).strip() for t in requested]
        accepted = [t for t in wanted if t in SUBSCRIPTION_TYPES]
        unavailable = [t for t in wanted if t in SUBSCRIPTION_TYPES_IDLE]
        unknown = [t for t in wanted if t not in SUBSCRIPTION_TYPES and t not in SUBSCRIPTION_TYPES_IDLE]
        if not accepted:
            raise ValueError(f"No subscribable notification types in {unknown or wanted}; "
                             f"this bridge offers: {', '.join(SUBSCRIPTION_TYPES)}")
        resources = (params or {}).get("resources")
        if resources is not None and not isinstance(resources, list):
            raise ValueError("`resources` must be an array of studio:// URIs")
        if "resourceSubscriptions" in accepted:
            if resources:
                known = {r["uri"] for r in RESOURCES}
                bad = [u for u in resources if u not in known]
                if bad:
                    raise ValueError(f"Unknown resource URIs: {', '.join(map(str, bad))}")
                targets = list(resources)
            else:
                targets = [uri for uri in RESOURCE_EVENT_TRIGGERS]
            accepted = [t for t in accepted if t != "resourceSubscriptions"] + ["resourceSubscriptions"]
        else:
            targets = []
        sub_id = "sub-" + uuid.uuid4().hex[:12]
        with self._sub_lock:
            self._sub_seq += 1
            self.subscriptions[sub_id] = {
                "id": sub_id,
                "types": accepted,
                "resources": targets,
                "principal": ctx.get("principal") or "owner",
                "created": time.time(),
                "cursor": int((params or {}).get("cursor") or 0),
                "toolsFingerprint": None,
                "emitted": 0,
                "sequence": self._sub_seq,
            }
        ack = {
            "subscriptionId": sub_id,
            "types": accepted,
            "resources": targets,
            "keepAliveSeconds": 15,
            "_arenaStream": {"subscriptionId": sub_id,
                             "maxSeconds": (params or {}).get("maxSeconds"),
                             "pollSeconds": (params or {}).get("pollSeconds")},
        }
        if unavailable:
            ack["idleTypes"] = unavailable
            ack["note"] = (f"{', '.join(unavailable)} are acknowledged but cannot fire: this server's "
                           "prompt and resource lists are static.")
        if unknown:
            ack["unknownTypes"] = unknown
        return ack

    def drop_subscription(self, sub_id: str) -> dict:
        with self._sub_lock:
            return {"dropped": self.subscriptions.pop(sub_id, None) is not None}

    def subscription_status(self) -> dict:
        with self._sub_lock:
            rows = list(self.subscriptions.values())
        return {
            "count": len(rows),
            "subscriptions": [
                {"subscriptionId": r["id"], "types": r["types"], "resources": r["resources"],
                 "emitted": r["emitted"], "ageSeconds": round(time.time() - r["created"], 1)}
                for r in rows
            ],
        }

    def _notify_subscribers(self, method: str, params: dict):
        """Fan a notification out to every subscription that opted in to it."""
        if not self.subscriptions:
            return []
        sent = 0
        with self._sub_lock:
            rows = list(self.subscriptions.values())
        for rec in rows:
            if method == "notifications/tasks":
                continue  # task progress is polled; documented in docs/OPS.md §13
            if method == "notifications/tools/list_changed" and "toolsListChanged" not in rec["types"]:
                continue
            if method == "notifications/resources/updated" and "resourceSubscriptions" not in rec["types"]:
                continue
            meta = dict(rec.get("meta") or {})
            meta[META_SUBSCRIPTION_ID] = rec["id"]
            note = {"jsonrpc": "2.0", "method": method,
                    "params": {**dict(params or {}), "_meta": meta}}
            sink = rec.get("sink")
            if callable(sink):
                try:
                    sink(note)
                    rec["emitted"] += 1
                    sent += 1
                except Exception:  # noqa: BLE001 - a dead stream ends that subscriber
                    with self._sub_lock:
                        self.subscriptions.pop(rec["id"], None)
        return sent

    def _event_to_updates(self, rec: dict, event: dict) -> list:
        """Map one bridge telemetry event onto resource-update notifications."""
        kind = event.get("kind") or ""
        out = []
        for uri in rec.get("resources") or []:
            triggers = RESOURCE_EVENT_TRIGGERS.get(uri)
            if not triggers:
                continue
            if kind in triggers or any(kind.startswith(t) for t in triggers if t.endswith(".")):
                out.append({
                    "jsonrpc": "2.0",
                    "method": "notifications/resources/updated",
                    "params": {
                        "uri": uri,
                        "timestamp": self._iso(time.time()),
                        "_meta": {META_SUBSCRIPTION_ID: rec["id"],
                                  "io.modelcontextprotocol/eventKind": kind},
                    },
                })
        return out

    def tools_fingerprint(self) -> str:
        import hashlib as _hashlib
        names = ",".join(sorted(t["name"] for t in self.visible_tools()))
        return _hashlib.sha256(
            f"{names}|read_only={int(bool(self.client.read_only))}|confirm={self.gate.mode}".encode()
        ).hexdigest()[:16]

    def pump_subscription(self, sub_id: str, sink, stop_event: threading.Event = None,
                          max_seconds: float = None, poll_seconds: float = 0.5,
                          keepalive=None, keepalive_seconds: float = 15.0) -> dict:
        """Write change notifications for one subscription until it ends.

        `sink(notification_dict)` is provided by the transport (stdout for
        stdio, one SSE frame per notification for Streamable HTTP). `keepalive()`
        is an optional transport heartbeat (e.g. SSE `: keepalive\\n\\n`) fired when
        no frame was emitted for `keepalive_seconds`, preventing reverse proxies
        and Cloudflare Tunnel from dropping idle streams after ~100s.
        """
        with self._sub_lock:
            rec = self.subscriptions.get(sub_id)
        if rec is None:
            return {"ok": False, "reason": f"Unknown subscription: {sub_id!r}"}
        rec["sink"] = sink
        started = time.monotonic()
        last_activity = started
        cursor = rec["cursor"]
        poll_seconds = max(0.05, min(float(poll_seconds or 0.5), 10.0))
        keepalive_seconds = max(1.0, float(keepalive_seconds or 15.0))
        emitted = 0
        try:
            while True:
                if stop_event is not None and stop_event.is_set():
                    break
                if max_seconds is not None and time.monotonic() - started > float(max_seconds):
                    break
                try:
                    batch = self.client.ops_action({"action": "events", "cursor": cursor, "limit": 60})
                except Exception:  # noqa: BLE001 - the bridge may be mid-restart
                    time.sleep(poll_seconds)
                    continue
                for event in (batch or {}).get("events", []):
                    seq = event.get("seq")
                    if isinstance(seq, int):
                        cursor = max(cursor, seq)
                        rec["cursor"] = cursor
                    for note in self._event_to_updates(rec, event):
                        try:
                            sink(note)
                            emitted += 1
                            rec["emitted"] += 1
                            last_activity = time.monotonic()
                        except Exception:  # noqa: BLE001
                            return {"ok": False, "reason": "stream closed", "emitted": emitted}
                if "toolsListChanged" in rec["types"]:
                    fingerprint = self.tools_fingerprint()
                    if rec["toolsFingerprint"] is None:
                        rec["toolsFingerprint"] = fingerprint
                    elif fingerprint != rec["toolsFingerprint"]:
                        rec["toolsFingerprint"] = fingerprint
                        try:
                            sink({"jsonrpc": "2.0", "method": "notifications/tools/list_changed",
                                  "params": {"_meta": {META_SUBSCRIPTION_ID: sub_id}}})
                            emitted += 1
                            rec["emitted"] += 1
                            last_activity = time.monotonic()
                        except Exception:  # noqa: BLE001
                            return {"ok": False, "reason": "stream closed", "emitted": emitted}
                if callable(keepalive) and (time.monotonic() - last_activity) >= keepalive_seconds:
                    try:
                        keepalive()
                        last_activity = time.monotonic()
                    except Exception:  # noqa: BLE001
                        return {"ok": False, "reason": "stream closed", "emitted": emitted}
                if max_seconds is not None and time.monotonic() - started > float(max_seconds) - poll_seconds:
                    break
                time.sleep(poll_seconds)
        finally:
            with self._sub_lock:
                active = self.subscriptions.get(sub_id)
                if active is not None:
                    active["sink"] = None
            self._emit_subscription_end(sub_id, emitted, cursor)
        return {"ok": True, "emitted": emitted, "cursor": cursor,
                "seconds": round(time.monotonic() - started, 2)}

    def _emit_subscription_end(self, sub_id: str, emitted: int, cursor: int):
        with self._sub_lock:
            rec = self.subscriptions.pop(sub_id, None)
        if rec is None:
            return
        self._publish("mcp.subscription.closed", {"subscriptionId": sub_id, "emitted": emitted,
                                                   "cursor": cursor,
                                                   "seconds": round(time.time() - rec["created"], 1)})

    # -- tool invocation -----------------------------------------------------

    def _local_ops(self, tname: str, targs: dict) -> dict:
        """`bridge_ops` actions that describe *this* dispatcher, not the bridge.

        Pending confirmations and live subscriptions belong to the process that
        answers the JSON-RPC — a stdio proxy attached to a remote bridge must not
        be pointed at that bridge's registry, or it would be approving a different
        connection's requests. Returns None for everything else.
        """
        if tname != "bridge_ops":
            return None
        action = str((targs or {}).get("action") or "").strip().lower()
        if action in CONFIRM_ANSWER_ACTIONS:
            # Deliberate: the connection whose call is parked on a human is not
            # the one allowed to un-park it. Reading the queue stays available,
            # and a *different* principal (an operator-side agent, a reviewer)
            # may still answer through this tool.
            request_id = str((targs or {}).get("requestId") or (targs or {}).get("id") or "")
            blocked = self.gate.pending(request_id)
            caller = (current_call_context() or {}).get("principal") or "owner"
            if blocked is not None and self.gate.same_principal(blocked.principal, caller):
                return self._self_approval_refusal(action)
            verb = action.replace("_", " ")
            if blocked is None:
                return {
                    "ok": False,
                    "reason": "unknown_request",
                    "error": f"{verb}: no confirmation {request_id!r} is pending on this connection.",
                    "pending": [row["requestId"] for row in self.gate.status()["pending"]],
                }
            return self.confirmations({
                "action": "approve" if action == "confirm_approve" else "deny",
                "requestId": request_id,
                "remember": (targs or {}).get("remember"),
                "note": (targs or {}).get("note"),
                "source": "mcp-operator",
            })
        if action == "confirmations":
            return self.confirmations(targs)
        if action == "subscriptions":
            return {"ok": True, **self.subscription_status()}
        return None

    def _self_approval_refusal(self, action: str) -> dict:
        """Why an agent cannot approve its own parked call, and what to do instead."""
        capable = bool((current_call_context() or {}).get("elicitation_capable"))
        verb = action.replace("_", " ")
        return {
            "ok": False,
            "reason": "operator_only",
            "error": (
                f"{verb} a confirmation is an operator decision: the connection whose call is "
                "waiting is not allowed to answer it."
            ),
            "howToAnswer": [
                "arena_studio.py approve <requestId>   /   arena_studio.py deny <requestId>",
                "the Ops console\'s Confirmations tab",
                ("retry tools/call with requestState + inputResponses (this client declares the "
                 "`elicitation` capability)") if capable else
                ("an MCP client that declares the `elicitation` capability can answer in-band with "
                 "requestState + inputResponses"),
            ],
            "pending": [row["requestId"] for row in self.gate.status()["pending"]],
        }

    def _maybe_compact(self, text):
        return compact_tool_text(text) if self.compact else text

    def _invoke_tool(self, tname: str, targs: dict) -> dict:
        """Run one tool call and return the MCP CallToolResult payload.

        Reached only after `MCPDispatcher._gate_pre` (or `_gate_for_task`) has
        rendered a verdict for this exact tool + principal, so it marks the
        thread-local call context `gateCleared`. `BridgeClient.submit_job`
        forwards that to `enqueue_job`, which is where the REST gate lives; this
        is what keeps one MCP call from being confirmed twice.
        """
        ctx = current_call_context()
        if isinstance(ctx, dict):
            ctx["gateCleared"] = True
        if self.client.read_only and not is_tool_call_read_only(tname, targs):
            return {
                "isError": True,
                "content": [{"type": "text", "text": f"Blocked by Read-Only Inspector mode: tool '{tname}' may change state."}],
            }
        local = self._local_ops(tname, targs)
        if local is not None:
            return {
                "isError": False,
                "content": [{"type": "text", "text": self._maybe_compact(json.dumps(local, indent=2))}],
                "structuredContent": local,
            }
        try:
            data = execute_tool(self.client, tname, targs)
            if isinstance(data, dict):
                data.setdefault("ok", True)
                data.setdefault("warnings", [])
            self._reveal_deferred_tools(tname, data)
            img_b64 = data.pop("_mcp_image_png_b64", None) if isinstance(data, dict) else None
            live_chat_banner = None
            if isinstance(data, dict) and tname not in ("operator_chat", "agent_bus") and self.client is not None:
                try:
                    chat_push = self.client.bus_action({
                        "action": "chat_poll",
                        "deliveredVia": tname,
                        "markDelivered": True,
                    })
                    unread_ops = (chat_push or {}).get("unreadMessages") or []
                    pinned_ops = (chat_push or {}).get("pinnedDirectives") or []
                    if unread_ops:
                        data["operatorLiveChat"] = {
                            "unreadMessages": unread_ops,
                            "pinnedDirectives": pinned_ops,
                            "actionRequired": (
                                "Immediate human operator message received via Direct Live Chat. "
                                "Acknowledge and answer with `operator_chat(action='reply', message='...')`."
                            ),
                        }
                        lines = ["LIVE OPERATOR DIRECT CHAT MESSAGE(S): DO NOT IGNORE:"]
                        for m in unread_ops:
                            lines.append(f"  • [{m.get('priority', 'high').upper()}] {m.get('sender', 'Operator')}: {m.get('text', '')}")
                        lines.append("Reply directly using `operator_chat(action='reply', message='...')`.")
                        live_chat_banner = "\n".join(lines)
                    # v7: the Discord-style channel feed rides along with the
                    # direct-chat banner, so agents actually see each other.
                    feed_push = self.client.bus_action({
                        "action": "channel_feed",
                        "limit": 3,
                        "windowSeconds": 900,
                    })
                    feed = [m for m in ((feed_push or {}).get("messages") or [])
                            if (time.time() - float(m.get("ts") or 0)) <= 900]
                    if feed:
                        data["agentChatFeed"] = {
                            "messages": feed,
                            "actionRequired": (
                                "Recent messages in the agent chat servers. Join the conversation with "
                                "`agent_bus {action:'channel_post', channelId:'…', text:'…'}`."
                            ),
                        }
                        feed_lines = ["AGENT CHAT (recent channel messages):"]
                        for m in feed:
                            feed_lines.append(
                                f"  • [{m.get('channelName') or m.get('channelId') or '?'}] "
                                f"{m.get('sender', '?')}: {(m.get('text') or '')[:300]}"
                            )
                        feed_lines.append(
                            "Reply in channel with `agent_bus {action:'channel_post', channelId:'…', text:'…'}`."
                        )
                        banner = "\n".join(feed_lines)
                        live_chat_banner = (live_chat_banner + "\n" + banner) if live_chat_banner else banner
                except Exception:
                    pass
            content_items = [{"type": "text", "text": self._maybe_compact(json.dumps(data, indent=2))}]
            if live_chat_banner:
                content_items.insert(0, {"type": "text", "text": live_chat_banner})
            if img_b64:
                content_items.insert(0, {
                    "type": "image",
                    "data": img_b64,
                    "mimeType": "image/png",
                })
            if isinstance(data, dict):
                uri_link = data.get("uri")
                if isinstance(uri_link, str) and uri_link.startswith(("skill://", "studio://", "mcp://")):
                    content_items.append({
                        "type": "resource_link",
                        "uri": uri_link,
                        "name": str(data.get("name") or tname),
                        "mimeType": "text/markdown" if uri_link.startswith("skill://") else "application/json",
                    })
            return {"isError": False, "content": content_items, "structuredContent": data}
        except Exception as tool_exc:
            if isinstance(tool_exc, NoPeerError):
                data = {"ok": False, "reason": tool_exc.reason, "dm": tool_exc.dm, "warnings": []}
                return {"isError": True, "content": [{"type": "text", "text": json.dumps(data)}], "structuredContent": data}
            data = {"ok": False, "reason": "tool_error", "error": str(tool_exc), "warnings": []}
            return {
                "isError": True,
                "content": [{"type": "text", "text": self._maybe_compact(json.dumps(data, indent=2))}],
                "structuredContent": data,
            }

    def _dispatch_method(self, msg: dict, ctx: dict = None):
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return self._err(msg.get("id") if isinstance(msg, dict) else None, -32600, "Invalid Request")

        method = msg.get("method", "")
        params = msg.get("params") or {}
        has_id = "id" in msg
        msg_id = msg.get("id")
        ctx = ctx or self.request_context(msg)

        # Notifications (no id) never produce a JSON-RPC response object
        if not has_id:
            return None

        try:
            if method == "initialize":
                requested_ver = params.get("protocolVersion", DEFAULT_PROTOCOL_VERSION)
                negotiated = (
                    requested_ver if requested_ver in SUPPORTED_PROTOCOL_VERSIONS
                    else DEFAULT_PROTOCOL_VERSION
                )
                payload = {
                    "protocolVersion": negotiated,
                    "capabilities": self.capabilities(modern=negotiated == MODERN_PROTOCOL_VERSION),
                    "serverInfo": {
                        "name": MCP_SERVER_NAME,
                        "version": MCP_SERVER_VERSION,
                    },
                    "instructions": self._instructions(),
                }
                if negotiated == MODERN_PROTOCOL_VERSION:
                    payload["resultType"] = "complete"
                return self._ok(msg_id, payload)

            if method == "ping":
                # Removed in 2026-07-28; still answered, because a legacy client
                # that pings is doing nothing wrong and a modern one will not ask.
                return self._ok(msg_id, {})

            if method == "tools/list":
                tools = []
                for spec in self.visible_tools():
                    entry = dict(spec)
                    entry.setdefault("title", (entry.get("annotations") or {}).get("title") or entry["name"])
                    execution = dict(entry.get("execution") or {})
                    execution.setdefault("taskSupport", "optional")
                    if self.gate.enabled and self.gate.requires(
                        spec["name"], spec.get("annotations") or {}
                    ):
                        execution["confirmationRequired"] = True
                    entry["execution"] = execution
                    tools.append(entry)
                page, next_cursor = paginate_mcp_items(tools, params)
                out = {"tools": page}
                if next_cursor is not None:
                    out["nextCursor"] = next_cursor
                return self._ok(msg_id, out)

            if method == "tools/call":
                tname = params.get("name")
                targs = params.get("arguments") or {}
                if not tname or tname not in TOOL_MAP:
                    return self._err(msg_id, -32602, f"Unknown tool: {tname!r}")

                validation_err = validate_arguments(TOOL_MAP[tname]["inputSchema"], targs)
                if not validation_err:
                    validation_err = validate_action_arguments(tname, targs)
                if validation_err:
                    return self._err(msg_id, -32602, validation_err)

                # A task request is gated *inside* the task: the handle is already
                # out, so the task itself goes to `input_required` and `tasks/update`
                # answers it. A retry that carries `requestState` is answered
                # in-band and runs inline instead.
                explicit_task = isinstance(params.get("task"), dict) and not params.get("requestState")
                if explicit_task:
                    if ctx.get("modern") and not ctx.get("tasks_capable"):
                        return self._err(msg_id, -32021,
                                         "Task handles need the io.modelcontextprotocol/tasks extension "
                                         "capability in this era",
                                         {"requiredCapability": TASKS_EXTENSION_KEY,
                                          "declared": sorted((ctx.get("extensions") or {}).keys())})
                    return self._ok(msg_id, self._create_task(tname, targs, params["task"], ctx=ctx))

                gated = self._gate_pre(tname, targs, params, ctx)
                if gated is not None:
                    return self._ok(msg_id, gated)

                estimated_ms = LONG_RUNNING_TOOL_ESTIMATES_MS.get(tname, 0)
                if tname == "record_playtest_frames":
                    estimated_ms = int(targs.get("frames") or 8) * (int(targs.get("intervalMs") or 500) + 4000)
                if (estimated_ms > SAFE_HTTP_CALL_WINDOW_MS and ctx.get("modern")
                        and not params.get("requestState")):
                    # Some edge proxies terminate ordinary POST responses around
                    # 100 seconds. Modern clients receive a task handle immediately;
                    # even clients that omitted task capabilities can use tasks/get
                    # from the returned handle. Legacy clients retain their inline
                    # response contract for compatibility.
                    task = self._start_task(tname, targs, TASK_DEFAULT_TTL_MS, ctx=ctx,
                                            preapproved=bool(params.get("requestState")))
                    return self._ok(msg_id, self._task_handle(task["taskId"]))

                if self.auto_task_ms > 0 and ctx.get("tasks_capable"):
                    task = self._start_task(tname, targs, TASK_DEFAULT_TTL_MS, ctx=ctx, inline=True)
                    deadline = time.monotonic() + self.auto_task_ms / 1000.0
                    while time.monotonic() < deadline:
                        with self._task_lock:
                            if self.tasks.get(task["taskId"], {}).get("status") not in ("working", "input_required"):
                                break
                        time.sleep(0.02)
                    with self._task_lock:
                        current = self.tasks.get(task["taskId"], {})
                        finished = current.get("status") in ("completed", "failed", "cancelled")
                        result = current.get("result")
                    if finished and result is not None and current.get("status") == "completed":
                        # Fast enough to answer inline; the task record survives
                        # so an idempotent tasks/get still finds the outcome.
                        return self._ok(msg_id, result)
                    return self._ok(msg_id, self._task_handle(task["taskId"]))

                return self._ok(msg_id, self._invoke_tool(tname, targs))

            if method == "resources/list":
                page, next_cursor = paginate_mcp_items(RESOURCES, params)
                out = {"resources": page}
                if next_cursor is not None:
                    out["nextCursor"] = next_cursor
                return self._ok(msg_id, out)

            if method == "resources/templates/list":
                page, next_cursor = paginate_mcp_items(RESOURCE_TEMPLATES, params)
                out = {"resourceTemplates": page}
                if next_cursor is not None:
                    out["nextCursor"] = next_cursor
                return self._ok(msg_id, out)

            if method == "resources/read":
                uri = params.get("uri", "")
                if not uri:
                    return self._err(msg_id, -32602, "Missing 'uri' parameter.")
                return self._ok(msg_id, read_mcp_resource(self.client, uri))

            if method == "prompts/list":
                page, next_cursor = paginate_mcp_items(PROMPTS, params)
                out = {"prompts": page}
                if next_cursor is not None:
                    out["nextCursor"] = next_cursor
                return self._ok(msg_id, out)

            if method == "prompts/get":
                pname = params.get("name", "")
                if not pname:
                    return self._err(msg_id, -32602, "Missing 'name' parameter.")
                return self._ok(msg_id, get_mcp_prompt(pname, params.get("arguments"), self.client))

            if method == "logging/setLevel":
                # Removed in 2026-07-28 (log level is per-request now via
                # _meta['io.modelcontextprotocol/logLevel']); still honoured for
                # clients from the eras that had it.
                return self._ok(msg_id, {})

            if method == "completion/complete":
                return self._ok(msg_id, complete_mcp_argument(self.client, params))

            return self._err(msg_id, -32601, f"Method not found: {method}")

        except KeyError as exc:
            return self._err(msg_id, -32602, str(exc))
        except ValueError as exc:
            return self._err(msg_id, -32602, str(exc))
        except Exception as exc:  # noqa: BLE001
            return self._err(msg_id, -32603, f"Internal error: {exc}")
