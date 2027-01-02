#!/usr/bin/env python3
"""
server.py — Multi-Peer HTTP Bridge + Native Streamable HTTP MCP Server (v7.5.0)

Runs locally on your PC (127.0.0.1:8077 by default) with ZERO pip dependencies.
Simultaneously serves:
  1. Roblox Studio local plugin peers (Edit + Play Server + Play Client bridge)
     via fast long-polling (`GET /api/poll`, `POST /api/result`).
  2. Native MCP Streamable HTTP endpoint (`POST /mcp`, `GET /mcp`, `DELETE /mcp`)
     implementing MCP 2026-07-28 + 2025-11-25 / 2025-06-18 / 2024-11-05 JSON-RPC 2.0
     (tools, live resources, resource templates, completions, prompts, tasks,
     subscriptions, MRTR confirmations, SEP-2243 routing headers, RFC 9728 OAuth
     protected-resource metadata, and SEP-1649 well-known Server Cards).
  3. REST API for CLI (`arena_studio.py` / `ab.ps1`) & remote cloud agents
     (`GET /api/health`, `GET /api/state`, `GET /api/agent-guide`,
      `GET /api/peers`, `POST /api/jobs`, `GET /api/jobs/<id>`,
      `POST /api/jobs/<id>/cancel`, `POST /api/queue/clear`,
      `GET|POST /api/snapshots`).
  4. Interactive Control Center & Next-Agent Handoff Hub (`GET /`) with live
     peer & job telemetry, quick actions, 1-click handoff prompts, generic
     starter prompts, MCP client config generators, live tool runner, and tips.
"""

import argparse
import errno
import gzip
import hashlib
import math
from functools import lru_cache
import ipaddress
from collections import deque
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socket
import socketserver
import json
import os
from pathlib import Path
import re
import secrets
import sys
import threading
import time
from urllib.parse import parse_qs, urlparse, urlsplit
import urllib.request
import uuid

from confirm_gate import (  # noqa: E402
    GATE_MODES,
    ConfirmGate,
    GateError,
    canonical_digest,
    danger_keys_in,
)
from mcp_core import (
    CONFIRM_GATED_TOOLS,
    BridgeClient,
    job_kind_is_read_only,
    job_tool_name,
    META_PROTOCOL_VERSION,
    MCPDispatcher,
    MODERN_PROTOCOL_VERSION,
    PEER_ONLINE_WINDOW,
    PROMPTS,
    RESOURCES,
    RESOURCE_TEMPLATES,
    SUPPORTED_PROTOCOL_VERSIONS,
    TOOL_MAP,
    TOOL_SPECS,
    READ_ONLY_JOB_TYPES,
    build_mcp_server_card,
    decode_mcp_header_value,
    is_tool_call_read_only,
    is_bus_action_read_only,
    run_bridge_self_test,
    take_subscription_stream,
)
from auth_core import PLACEHOLDER_TOKEN, ROLE_RANK, TokenStore, path_scope, token_fingerprint
from bus_core import AgentBus
import workflow_core
from telemetry import Telemetry
from mcp_core import resolve_launch_preset
from tunnel_manager import TunnelManager
import webtools

from _version import VERSION  # noqa: F401 (single source; see _version.py)
#: What to actually do about a tunnel that is not publishing, keyed by the
#: machine-readable reason the manager reports. A state name ("blocked",
#: "unavailable") tells the operator nothing they can act on; this does.
TUNNEL_REMEDIES = {
    "rate_limited": (
        "Cloudflare is throttling quick-tunnel provisioning. Leave the supervisor "
        "running while it retries with a longer cooldown; repeated restarts can "
        "extend the throttle. For a stable hostname, configure a named tunnel with "
        "`--tunnel-token` and `--tunnel-name`, or run another tunnel externally and "
        "pass its URL with `--public-url`."
    ),
    "startup_stalled": (
        "cloudflared did not answer its quick-tunnel provisioning request. The "
        "supervisor restarts it and falls back from QUIC to HTTP/2. If it stalls "
        "again, test `cloudflared tunnel --url http://127.0.0.1:<port> "
        "--protocol http2` directly, allow outbound UDP 7844/TCP 443, or use a "
        "named tunnel with `--tunnel-token` and `--tunnel-name`."
    ),
    "blocked_no_token": (
        "The bridge will not publish an unauthenticated endpoint. Start it with a "
        "credential: `python setup.py --tunnel` (writes bridge.token), or "
        "`python server.py --auth --tunnel`."
    ),
    "no_binary": (
        "No tunnel binary is on PATH. macOS: `brew install cloudflared`; Windows: "
        "`winget install --id Cloudflare.cloudflared`; Debian: "
        "`sudo apt install cloudflared`. Or skip the supervised tunnel, run "
        "`ngrok http <port>` yourself and pass `--public-url https://<host>`."
    ),
    "named_no_url": (
        "A named tunnel is connected, but the bridge cannot read its hostname from "
        "Cloudflare. Pass `--tunnel-name <hostname>` or `--public-url "
        "https://<hostname>` so it can advertise and probe the public URL. "
        "If you meant a random quick tunnel, clear TUNNEL_TOKEN in this shell and restart."
    ),
    "not_requested": (
        "No tunnel was requested. Add `--tunnel` to publish the bridge, or "
        "`--public-url https://your-host` to report a tunnel you run yourself."
    ),
}


def _tunnel_remedy(code: str) -> str:
    return TUNNEL_REMEDIES.get(code, "")


@lru_cache(maxsize=8)
def _cached_offline_viewport(source: str, seed: int, theme: str, preset: str,
                            include_hud: bool, show_labels: bool, show_grid: bool,
                            width: int, height: int, yaw: float, pitch: float,
                            zoom: float, quality: str, is_fallback: bool) -> dict:
    """Bounded cache for deterministic offline renders; live Studio is never cached."""
    import base64 as _b64
    from mcp_core import build_offline_3d_showcase_scene
    from scene_auditor import audit_3d_hierarchy
    from viewport_renderer import render_scene_png

    ws_tree, gui_tree, lighting, label = build_offline_3d_showcase_scene(
        source=source, seed=seed, theme=theme)
    png_bytes, meta = render_scene_png(
        workspace_tree=ws_tree, gui_tree=gui_tree, lighting_props=lighting,
        width=width, height=height, camera_preset=preset,
        include_hud=include_hud, show_labels=show_labels, show_grid=show_grid,
        yaw_offset_deg=yaw, pitch_offset_deg=pitch, zoom=zoom, quality=quality)
    audit = audit_3d_hierarchy(ws_tree)
    audit["path"] = source
    source_label = (f"{label} (Offline Preview — connect Studio for live Workspace)"
                    if is_fallback else label)
    return {
        "ok": True,
        "mode": "offline_fallback" if is_fallback else "offline_showcase",
        "isFallback": is_fallback,
        "source": source,
        "sourceLabel": source_label,
        "imageBase64": _b64.b64encode(png_bytes).decode("ascii"),
        "meta": meta,
        "audit": audit,
    }


# PEER_ONLINE_WINDOW is imported from mcp_core (single source of truth,
# shared with the client-side freshness checks there). It is sized to the
# plugin poll cadence documented at its definition, not to the happy path.
DEFAULT_MAX_BODY_BYTES = 32 * 1024 * 1024  # 32 MB ceiling for .rbxlx / batch image uploads
HERE = Path(__file__).resolve().parent

#: The only routes that still accept `?token=` (v6.1.0, P0-S2). These are the
#: three the Studio plugin itself calls, and `HttpService:RequestAsync` cannot be
#: relied on to send an Authorization header across every Studio build. The
#: credential baked into `ArenaBridge.lua` is a *dedicated write token* minted by
#: `setup.py` — not the owner credential — so a leaked plugin URL is revocable
#: from `/api/tokens` without rotating the whole bridge.
PLUGIN_QUERY_TOKEN_PATHS = frozenset({"/api/poll", "/api/result"})
SNAPSHOT_DIR = HERE / "snapshots"
SNAPSHOT_RETENTION = 30


class BodyLimitError(ValueError):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


class ConfirmationRequired(PermissionError):
    """A REST enqueue was blocked by the human-in-the-loop gate (v6.1.0).

    Carries the machine-readable detail (`requestId`, `expiresAt`) so
    `POST /api/jobs` can answer `403` with the pending request id instead of
    enqueuing the job — the same decision `tools/call` makes in `_gate_pre`.
    """

    def __init__(self, detail: dict):
        detail = dict(detail or {})
        super().__init__(detail.get("error") or "confirmation required")
        self.detail = detail
        self.request_id = detail.get("requestId")


def _now() -> float:
    return time.time()


def build_agent_guide(state_snapshot: dict, origin: str = "http://127.0.0.1:8077") -> dict:
    """Structured onboarding guide for any human operator or next AI agent."""
    categories = {}
    for spec in TOOL_SPECS:
        cat = "read_only" if spec.get("annotations", {}).get("readOnlyHint") else "mutating"
        categories.setdefault(cat, []).append(spec["name"])
    return {
        "name": "arena-roblox-studio-mcp",
        "version": VERSION,
        "origin": origin,
        "endpoints": {
            "dashboard": f"{origin}/",
            "mcp_streamable_http": f"{origin}/mcp",
            "mcp_stdio": "python mcp_server.py",
            "well_known_mcp": f"{origin}/.well-known/mcp.json",
            "well_known_server_card": f"{origin}/.well-known/mcp/server-card.json",
            "oauth_protected_resource": f"{origin}/.well-known/oauth-protected-resource/mcp",
            "health": f"{origin}/api/health",
            "state": f"{origin}/api/state",
            "peers": f"{origin}/api/peers",
            "jobs": f"{origin}/api/jobs",
            "snapshots": f"{origin}/api/snapshots",
            "direct_chat": f"{origin}/api/chat",
            "import_web_ui": f"{origin}/api/ui/import-web",
            "export_web_ui": f"{origin}/api/ui/export-web",
            "ui_designer": f"{origin}/api/designer",
            "studio_time_tracking": f"{origin}/api/developer/time",
            "agent_guide": f"{origin}/api/agent-guide",
            "self_test": f"{origin}/api/self-test",
        },
        "runtimeRequirements": {
            "editPeer": "Required for live inspection, writes, import, snapshots and persistent-place edits.",
            "serverPeer": "Required for live server probes, playtest state and server console.",
            "clientPeer": "Required for client-only runtime probes; some server peers can forward when a player client is attached.",
            "offlineTools": [
                "diagnose_connection (bridge registry only)", "search_tools", "audit_localization",
                "audit_onboarding_plan", "search_skills", "apply_skill", "skill_references",
                "browse_kit", "search_assets", "search_cloud_icons",
                "luau_check (when host binaries are installed)",
                "render_offline with an exported hierarchy tree",
                "import_ui_from_web", "ui_designer", "export_ui_to_web", "build_vfx_emitter", "de_slop_audit",
                "spawn_kit_mesh", "kitbash_mesh_prop", "build_combat_hitbox",
                "configure_camera_rig", "generate_sfx_soundbank", "operator_chat",
            ],
            "peerFreshnessSeconds": 5,
        },
        "toolCounts": {
            "total": len(TOOL_SPECS),
            "readOnly": len(categories.get("read_only", [])),
            "mutating": len(categories.get("mutating", [])),
        },
        "toolsByMode": categories,
        "agentCapabilities": {
            "webAndDashboardUiImport": (
                "UI can be imported directly from the Web (HTML/CSS/Tailwind/SVG/JSON) and from the Control Center "
                "Dashboard using `import_ui_from_web` or `POST /api/ui/import-web`."
            ),
            "uiDesigner": (
                "Use `ui_designer` for sentence-to-screen drafts, editable layers, structured logic, animation/Luau "
                "export, PNG effect preservation, and confirmed Studio installation. Preview and export need no peer."
            ),
            "meshFirst3DBuilding": (
                "3D Meshes (`spawn_kit_mesh`, `import_rbxmx`, `MeshPart`, `SpecialMesh`, 520-model CC0 catalog) "
                "must be prioritized over basic blocky `Part` primitives."
            ),
            "deSlopAndVisualClarity": (
                "Divert from AI-slop artifacts (`—` em-dashes, robotic filler connectors like Furthermore/Moreover/Delve, "
                "and wall-of-text dumps). Enforce visual clarity with iconography and `de_slop_audit`."
            ),
            "directOperatorLiveChat": (
                "True Direct Live Chat (`operator_chat` and `/api/chat`) delivers human operator messages directly "
                "into the agent's active MCP tool responses (`operatorLiveChat`), never relying on ignored broadcasts."
            ),
        },
        "cliQuickReference": [
            r".\ab.ps1 health",
            r".\ab.ps1 ping",
            r".\ab.ps1 state",
            r".\ab.ps1 survey",
            r".\ab.ps1 tree Workspace --depth 3",
            r".\ab.ps1 search SpawnLocation --root Workspace",
            r".\ab.ps1 grep RemoteEvent --root ReplicatedStorage",
            r".\ab.ps1 read ServerScriptService.Main --start 1 --end 120 --numbers",
            r".\ab.ps1 edit ServerScriptService.Main --old 'DEBUG = false' --new 'DEBUG = true' --replace",
            r".\ab.ps1 check ./src",
            r".\ab.ps1 drift ./src ServerScriptService.App",
            r".\ab.ps1 sync  ./src ServerScriptService.App",
            r".\ab.ps1 import-image ./art/banner.png --target Workspace --apply-mode surface_gui",
            r".\ab.ps1 gen-image icon_coin --size 128 --target StarterGui --apply-mode screen_gui",
            r".\ab.ps1 icons 'golden cat'",
            r".\ab.ps1 template full_stud_ui_suite",
            r".\ab.ps1 install-module all --parent ReplicatedStorage.Shared",
            r".\ab.ps1 prefab ui_kenney_shop_window",
            r".\ab.ps1 prefab lighting_cinematic_sunset",
            r".\ab.ps1 scenario --mode play --server-code 'return {players = #game.Players:GetPlayers()}'",
        ],
        "keyTips": [
            "Import UI from the Web & Dashboard: use `import_ui_from_web` (or the Control Center Web UI Importer) to convert HTML/CSS/Tailwind/SVG/JSON directly into responsive Roblox `StarterGui` hierarchies.",
            "Prioritize 3D Meshes over blocky primitives: use `spawn_kit_mesh`, `import_rbxmx`, `MeshPart`, `SpecialMesh`, and the 520-model CC0 catalog instead of plain `Part` blocks.",
            "De-Slop & Visual Clarity: never emit em-dashes (`—`), robotic filler connectors (`Furthermore`, `Moreover`, `Delve`, `Tapestry`), or wall-of-text dumps; run `de_slop_audit` and pair HUD labels with icons.",
            "Direct Operator Live Chat: unread messages from the human operator are automatically injected into every MCP tool result (`operatorLiveChat`); always reply immediately via `operator_chat(action='reply', message='...')`.",
            "Survey before building: run `survey_place` (includeSource=false on large places, then `script_read` / `script_grep` selectively).",
            "Validate Luau offline first: `luau_check` runs `luau-compile` + `luau-analyze` to catch syntax errors and non-strict undefined globals before touching Studio.",
            "Target the right DataModel: use `dm='edit'` for persistent place changes, `dm='server'` for live Play/Run server state, and `dm='client'` for live player client state. Runtime tools fail fast when the required peer is absent.",
            "`run_playtest_scenario` is successful only with a live server peer, successful requested probes, and a confirmed retained/stopped session; use `keepAlive` and the console cursor/slice fields deliberately.",
            "`render_offline` can render a previously exported hierarchy tree without a Studio peer; use `screenshot_gui` with `dm='client', path='PlayerGui'` when live absolute UI measurements are needed.",
            "Bust cached ModuleScripts when editing live packages: pass `replaceInstance=true` (or `--replace` in CLI) or evaluate via `require_fresh`.",
            "Protect refactors: pass `expectedHash` on edits and create a rollback point with `manage_snapshots(action='create')` before multi-script updates.",
            "All mutating operations wrap inside `ChangeHistoryService` recordings so a single Ctrl+Z in Studio cleanly undoes an entire build or sync.",
        ],
        "live": state_snapshot,
    }


# ----------------------------------------------------------------------------
# Thread-safe Multi-Peer Bridge State
# ----------------------------------------------------------------------------

class BridgeState:
    def __init__(
        self,
        token: str = "",
        read_only: bool = False,
        compact: bool = None,
        defer_tools: bool = None,
        toolsets=None,
        guard_place_id: int = None,
        state_dir: str = None,
        auto_tunnel: bool = False,
        tunnel_flavor: str = "auto",
        tunnel_protocol: str = "auto",
        tunnel_token: str = None,
        tunnel_name: str = None,
        public_url: str = None,
        tunnel_binary: str = None,
        sweep_interval: float = 300.0,
        sweep_offline_seconds: float = 900.0,
        require_confirm: str = "off",
        confirm_ttl_seconds: float = 180.0,
        confirm_allowance_seconds: float = 600.0,
        confirm_wait_seconds: float = 45.0,
        auto_task_ms: float = None,
        allowed_origins=None,
        max_body_bytes: int = None,
    ):
        self.token = token or ""
        self.read_only = bool(read_only)
        if compact is None:
            compact = os.environ.get("BRIDGE_COMPACT", "").strip().lower() in ("1", "true", "yes", "on")
        self.compact = bool(compact)
        if defer_tools is None:
            defer_tools = os.environ.get("BRIDGE_DEFER_TOOLS", "").strip().lower() in ("1", "true", "yes", "on")
        self.defer_tools = bool(defer_tools)
        self._toolsets_requested = toolsets  # normalized by MCPDispatcher
        self.guard_place_id = int(guard_place_id) if guard_place_id else None
        self.started = _now()
        self.state_dir = Path(state_dir) if state_dir else (HERE / "bridge_state")
        self.state_dir.mkdir(parents=True, exist_ok=True)
        raw_origins = allowed_origins if allowed_origins is not None else os.environ.get("BRIDGE_ALLOWED_ORIGINS", "")
        if isinstance(raw_origins, (list, tuple, set)):
            self.allowed_origins = {str(o).strip().rstrip("/") for o in raw_origins if str(o).strip()}
        else:
            self.allowed_origins = {o.strip().rstrip("/") for o in str(raw_origins).split(",") if o.strip()}
        # v7.0.1: preview/dev proxies (codespaces, E2B, ngrok http, any `--public-url`
        # that differs from the Host header) put the page on one origin and forward
        # to another. `trust_proxy_host=True` accepts that origin *only* once the
        # caller has already presented a valid token, so it can never turn the
        # origin guard into a free pass — see `_is_allowed_origin`.
        raw_trust = os.environ.get("BRIDGE_TRUST_PROXY_HOST", "")
        self.trust_proxy_host = str(raw_trust).strip().lower() in ("1", "true", "yes", "on")
        # v7.0.1: a hosted preview (Arena, Codespaces, StackBlitz) shows the app
        # INSIDE an iframe on a different origin. `X-Frame-Options: DENY` and
        # `frame-ancestors 'none'` make that iframe blank, so the operator sees a
        # working server and an empty preview. Opt in for those hosts only.
        raw_frame = os.environ.get("BRIDGE_FRAME_ANCESTORS", "").strip()
        self.frame_ancestors = [o.strip().rstrip("/") for o in raw_frame.split(",") if o.strip()]
        # A prepackaged sandbox knows its own preview domain, so the operator does
        # not have to paste an origin containing a random id. `*` is deliberately
        # not accepted: it would let any site frame the console.
        raw_patterns = os.environ.get("BRIDGE_FRAME_PATTERNS", "").strip()
        self.frame_wildcards = [p.strip().rstrip("/") for p in raw_patterns.split(",") if p.strip()]
        # Filled in by `create_http_server` from the *bound* socket, so a `--port 0`
        # reports the port that is actually listening rather than the one requested.
        self.bind_host = None
        self.bind_port = None
        raw_max_body = max_body_bytes if max_body_bytes is not None else os.environ.get("BRIDGE_MAX_BODY_BYTES")
        try:
            self.max_body_bytes = max(4096, int(raw_max_body)) if raw_max_body else DEFAULT_MAX_BODY_BYTES
        except (TypeError, ValueError):
            self.max_body_bytes = DEFAULT_MAX_BODY_BYTES

        self.lock = threading.RLock()
        self.poll_cv = threading.Condition(self.lock)

        # peer_id -> peer metadata dict
        self.peers = {}
        # Rejected Studio-plugin poll/result attempts. Auth runs before
        # record_poll, so without this an empty registry cannot tell
        # 'plugin polling with a stale token' from 'Studio never opened'.
        self.plugin_auth_rejections = 0
        self.plugin_auth_last_at = None
        self.plugin_auth_last_status = None
        self.plugin_auth_last_path = None
        # F1 (2026-12-27): fingerprint the rejected plugin presented (tf=
        # query param, sent on every poll). Compared against this bridge's
        # own token fingerprint in plugin_auth_summary so diagnostics can
        # name a wrong-folder install instead of a bare rejection count.
        self.plugin_auth_last_fingerprint = None
        # F2 (2026-12-27): async self-test tasks behind POST
        # /api/self-test/start + GET /api/tasks/<id> (see start_self_test_task).
        self.async_tasks = {}
        self._async_task_lock = threading.Lock()
        # A2 (2026-12-27): opt-in session recorder. Events carry job ids,
        # kinds, dms and outcomes only -- never payloads, results or tokens --
        # so a recording can be replayed in CI (replay_session.py) or shared
        # for debugging without leaking place content or credentials.
        self._recorder = {"enabled": False, "startedAt": None, "startedMono": None,
                          "events": 0, "seq": 0, "file": None, "handle": None,
                          "lock": threading.Lock()}
        _record_env = os.environ.get("ARENA_RECORD_SESSION", "").strip()
        if _record_env:
            _record_path = None if _record_env == "1" else Path(_record_env)
            if _record_path is not None and not _record_path.is_absolute():
                _record_path = HERE / _record_path
            self.start_recording(_record_path)
        # job_id -> job dict
        self.jobs = {}
        # job_id -> threading.Event signaled immediately on job completion/cancellation
        self.job_events = {}
        # Ordered deque of queued job IDs waiting to be claimed by a matching peer
        self.pending = deque()
        # Bounded history of recent job IDs (max 500)
        self.history = deque(maxlen=500)
        # Durable, compressed script snapshots with a bounded retention policy.
        self.snapshots = deque(maxlen=SNAPSHOT_RETENTION)
        self._load_snapshots()
        # Active Streamable HTTP session IDs
        self.session_id = "mcp-" + uuid.uuid4().hex[:16]

        self.mcp_client = BridgeClient(
            direct_dispatch=self.direct_dispatch,
            read_only=self.read_only,
            default_place_id=self.guard_place_id,
        )
        # v5.4.0: the confirmation gate. It lives next to the dispatcher because
        # `requestState` is signed with this bridge's secret and the pending
        # registry is what the Ops console reads and answers.
        self.confirm_mode = str(require_confirm or "off").strip().lower() or "off"
        self.confirm_gate = ConfirmGate(
            mode=self.confirm_mode,
            secret=self.token or None,
            ttl_seconds=float(confirm_ttl_seconds or 180.0),
            allowance_seconds=float(confirm_allowance_seconds or 600.0),
            destructive_tools=CONFIRM_GATED_TOOLS,
            hook=lambda kind, detail: self.publish_mcp_event(kind, detail),
        )
        self.mcp_dispatcher = MCPDispatcher(
            self.mcp_client,
            gate=self.confirm_gate,
            auto_task_ms=auto_task_ms,
            legacy_wait_seconds=confirm_wait_seconds,
            compact=self.compact,
            defer_tools=self.defer_tools,
            toolsets=self._toolsets_requested,
        )
        self.toolsets = self.mcp_dispatcher.toolsets
        self.toolset_presets = self.mcp_dispatcher.toolset_presets

        # --- v5 ops platform -------------------------------------------------
        self.telemetry = Telemetry(self.state_dir)
        self.bus = AgentBus(self.state_dir / "bus.json")
        # v8.0.0: outbound webhooks (task/tunnel events -> operator systems).
        self._webhooks = self._load_webhooks()
        self._webhook_lock = threading.Lock()
        self._webhook_queue = []
        self._webhook_thread = threading.Thread(
            target=self._webhook_worker, daemon=True, name="arena-webhooks")
        self._webhook_thread.start()
        self.tokens = TokenStore(self.state_dir / "tokens.json", primary_token=self.token)
        # v6.1.0 (P0-S2): one-shot, short-lived tickets so `EventSource` (which
        # cannot set an Authorization header) can stream without the owner token
        # ever appearing in a URL. ticket -> {"exp": float, "principal": str}
        self._sse_tickets = {}
        self._sse_ticket_lock = threading.Lock()
        # v7.0.6: one-shot, loopback-only tickets that let the *local* console
        # collect the credential it owns without an open bridge and without the
        # operator pasting bridge.token by hand. Single use, 60 s, never valid for
        # a tunnel/LAN request, and never accepted in place of a credential on any
        # other route.
        self._boot_tickets = {}
        self._boot_ticket_lock = threading.Lock()
        self.tunnel = TunnelManager(
            port=int(os.environ.get("BRIDGE_PORT", 8077)),
            binary=tunnel_binary,
            flavor=tunnel_flavor,
            protocol=tunnel_protocol,
            named_token=tunnel_token,
            name=tunnel_name,
            public_url=public_url,
            state_dir=self.state_dir,
            auto_start=bool(auto_tunnel),
        )
        # Automatic stale-agent sweeping (0 disables the background sweep).
        self.sweep_interval = max(0.0, float(sweep_interval or 0))
        self.sweep_offline_seconds = max(60.0, float(sweep_offline_seconds or 900))
        self._last_sweep = 0.0
        self._sweeps = 0
        # Multi-studio fleet: pinned peer (the "active studio"), labels, and the
        # persisted fleet file. Routing prefers the pin, then falls back to auto
        # so a closed Studio cannot silently stall the queue.
        self._fleet_path = self.state_dir / "fleet.json"
        self.studio_pin = None
        self.peer_labels = {}
        #: Set when `fleet.json` could not be read or written; surfaced on
        #: `fleet_snapshot()` so a silently reset pin is visible (P1-B4).
        self.fleet_load_warning = None
        self._load_fleet()
        # Maintenance switch: keep accepting work, stop handing it to Studio.
        self.queue_paused = False
        self.queue_paused_reason = None
        self.queue_paused_at = None
        # Job dedupe + retry bookkeeping
        self.idempotency = {}
        self._reaper_stop = threading.Event()
        self._reaper = threading.Thread(target=self._reap_loop, name="job-reaper", daemon=True)
        self._reaper.start()

        self.telemetry.events.emit("bridge.start", {
            "version": VERSION,
            "readOnly": self.read_only,
            "tools": len(TOOL_SPECS),
            "authMode": "scoped" if self.token else "open",
        })
        self.telemetry.audit.append(
            "bridge.start",
            actor="system",
            detail={"version": VERSION, "readOnly": self.read_only, "authMode": "scoped" if self.token else "open"},
        )

    # -- auth ----------------------------------------------------------------

    def authenticate(self, supplied: str = None, is_loopback: bool = False, required: str = "read"):
        """Resolve a raw token into an auth context.

        Returns (context, error). `error` is a dict with `code`/`error` when the
        request must be rejected. Auth is disabled entirely when no token is set,
        which preserves the historical zero-config localhost experience.
        """
        if not self.token and not self.tokens.records:
            return {"role": "admin", "id": "open", "label": "auth-disabled"}, None
        record, rate = self.tokens.authenticate(supplied)
        if record is None:
            # No anonymous bypass: a configured token is required for every path
            # that is not explicitly public (dashboard HTML and /api/health).
            return None, {"code": 401, "error": "bad token"}
        if rate and not rate.get("allowed"):
            return None, {
                "code": 429,
                "error": "rate limit exceeded for this token",
                "retryAfter": rate.get("retryAfter", 1),
            }
        if not TokenStore.role_allows(record.role, required):
            return None, {
                "code": 403,
                "error": f"token role '{record.role}' cannot perform '{required}' actions",
            }
        ctx = {
            "role": record.role,
            "id": record.id,
            "label": record.label,
            "remaining": (rate or {}).get("remaining"),
        }
        if record.id != "primary":
            self.telemetry.metrics.inc("bridge_token_requests_total", 1, {"token": record.id, "role": record.role})
        return ctx, None

    # -- background reaper ---------------------------------------------------

    def _reap_loop(self):
        while not self._reaper_stop.wait(2.0):
            try:
                self.reap_jobs()
            except Exception:  # noqa: BLE001 - the reaper must never die
                continue
            if self.sweep_interval <= 0:
                continue
            try:
                if _now() - self._last_sweep >= self.sweep_interval:
                    self.auto_sweep()
            except Exception:  # noqa: BLE001 - the sweeper must never kill the reaper
                continue
            try:
                # Unanswered confirmations must not linger: expire them so the
                # Ops console and /api/confirmations only ever show live ones.
                self.confirm_gate.expire_stale()
            except Exception:  # noqa: BLE001
                continue

    def auto_sweep(self) -> dict:
        """Release tasks held by agents that stopped heart-beating.

        Runs on the reaper thread every `sweep_interval` seconds. A no-op sweep is
        cheap and deliberately silent; a sweep that releases work is broadcast on
        the bus, recorded in the audit log and counted in metrics.
        """
        result = self.bus.sweep_stale(self.sweep_offline_seconds)
        self._last_sweep = _now()
        self._sweeps += 1
        if result.get("tasksReaped"):
            self.telemetry.metrics.inc("bridge_agents_reaped_total", len(result.get("agents") or []))
            self.telemetry.metrics.inc("bridge_tasks_released_total", result["tasksReaped"])
            self.telemetry.events.emit("bus.sweep", {
                "released": result["tasksReaped"], "agents": result.get("agents", []),
            }, level="warn")
            self.telemetry.audit.append("bus.sweep", actor="sweeper",
                                        detail={"released": result["tasksReaped"],
                                                "agents": result.get("agents", [])})
        return result

    def pause_queue(self, reason: str = None) -> dict:
        """Stop handing jobs to Studio; new work still queues (nothing is lost)."""
        with self.lock:
            self.queue_paused = True
            self.queue_paused_reason = (reason or "paused by operator")[:200]
            self.queue_paused_at = _now()
            queued = len(self.pending)
        self.telemetry.events.emit("queue.paused", {"reason": self.queue_paused_reason, "queued": queued}, level="warn")
        self.telemetry.audit.append("queue.pause", actor="operator", detail={"reason": self.queue_paused_reason, "queued": queued})
        return {"paused": True, "reason": self.queue_paused_reason, "queued": queued}

    def resume_queue(self) -> dict:
        with self.lock:
            was_paused = self.queue_paused
            paused_for = round(_now() - self.queue_paused_at, 1) if self.queue_paused_at else 0
            self.queue_paused = False
            self.queue_paused_reason = None
            self.queue_paused_at = None
            queued = len(self.pending)
        with self.poll_cv:
            self.poll_cv.notify_all()
        if was_paused:
            self.telemetry.events.emit("queue.resumed", {"queued": queued})
            self.telemetry.audit.append("queue.resume", actor="operator", detail={"queued": queued, "pausedSeconds": paused_for})
        return {"paused": False, "queued": queued, "pausedSeconds": paused_for}

    def reap_jobs(self) -> dict:
        """Fail timed-out jobs and re-queue work orphaned by a dead/absent peer.

        v6.1.0 (P1-B1): the orphan path re-queued *forever*. `attempts` was
        incremented but never compared with anything, so a payload that reliably
        kills the Studio peer (a `run_luau` that hard-crashes the place) came back
        on every sweep, indefinitely — and every requeue looked like progress.
        Orphan requeues are now capped at `max(2, maxRetries + 2)` *claims*; past
        that the job fails as `peer_crash_loop`, is audited, and stops consuming
        peers. `attempts` is owned solely by the claim path (`poll_for_job`) so it
        means "times handed to a peer", and `requeues` counts sweep recoveries.
        """
        now = _now()
        recovered = 0
        timed_out = 0
        crash_loops = 0
        with self.lock:
            online = {p["peerId"] for p in self._active_peers_unlocked() if p["online"]}
            for job in list(self.jobs.values()):
                if job.get("status") != "running":
                    continue
                claimed = job.get("claimed") or now
                timeout = float(job.get("timeout") or 120.0)
                owner = job.get("claimedBy")
                orphaned = bool(owner) and owner not in online and (now - claimed) > 20.0
                if orphaned:
                    attempts = int(job.get("attempts") or 0)
                    cap = max(2, int(job.get("maxRetries") or 0) + 2)
                    if attempts >= cap:
                        job["status"] = "error"
                        job["ok"] = False
                        job["error"] = (
                            f"peer_crash_loop after {attempts} attempts: peer {owner} took the job "
                            f"and stopped responding each time (cap {cap}). The payload is treated "
                            f"as fatal to the peer; fix it or raise maxRetries."
                        )
                        job["finished"] = now
                        job["claimedBy"] = None
                        job["claimed"] = None
                        job["duration_ms"] = round((now - (job.get("created") or now)) * 1000, 1)
                        job["note"] = (job.get("note") or "") + f" [crash loop: peer {owner} died {attempts}×]"
                        crash_loops += 1
                        evt = self.job_events.get(job["id"])
                        self.telemetry.record_job(job)
                        self.telemetry.events.emit("job.crash_loop", {
                            "id": job["id"], "type": job["type"], "peer": owner,
                            "attempts": attempts, "cap": cap,
                        }, level="error")
                        audit_entry = self.telemetry.audit.append(
                            "job.crash_loop", actor="reaper", target=job["id"],
                            detail={"type": job["type"], "peer": owner,
                                    "attempts": attempts, "cap": cap}, outcome="error")
                        job["auditSeq"] = audit_entry.get("seq")
                        if evt:
                            evt.set()
                        continue
                    job["status"] = "queued"
                    job["claimedBy"] = None
                    job["claimed"] = None
                    # Counts *recoveries*, so it is always one behind `attempts`
                    # for a job that eventually ran: the sweep that gives up on it
                    # is a failure, not a requeue.
                    job["requeues"] = int(job.get("requeues") or 0) + 1
                    job["note"] = (job.get("note") or "") + f" [requeued: peer {owner} went away]"
                    if job["id"] not in self.pending:
                        self.pending.append(job["id"])
                    recovered += 1
                    self.poll_cv.notify_all()
                    self.telemetry.events.emit("job.requeued_orphan", {"id": job["id"], "type": job["type"], "peer": owner}, level="warn")
                    continue
                if (now - claimed) > timeout:
                    job["status"] = "error"
                    job["ok"] = False
                    job["error"] = f"timeout after {timeout:.0f}s in {'peer ' + owner if owner else 'queue'}"
                    job["finished"] = now
                    job["duration_ms"] = round((now - claimed) * 1000, 1)
                    timed_out += 1
                    evt = self.job_events.get(job["id"])
                    self.telemetry.record_job(job)
                    audit_entry = self.telemetry.audit.append("job.timeout", actor="reaper", target=job["id"],
                                                              detail={"type": job["type"], "peer": owner}, outcome="error")
                    job["auditSeq"] = audit_entry.get("seq")
                    if evt:
                        evt.set()
        self.telemetry.metrics.inc("bridge_jobs_reaped_total", recovered + timed_out)
        if crash_loops:
            self.telemetry.metrics.inc("bridge_jobs_crash_loop_total", crash_loops)
        return {"recovered": recovered, "timedOut": timed_out, "crashLoops": crash_loops}

    # -- SSE tickets (v6.1.0, P0-S2) ------------------------------------------

    def issue_sse_ticket(self, principal: str = "dashboard", ttl_seconds: float = 30.0) -> str:
        """Mint a single-use ticket for the event stream.

        `EventSource` cannot send an Authorization header, so the dashboard used
        to put the owner token in the query string — which then leaked into
        proxies, access logs and browser history. A 30-second, one-shot ticket
        bound to the requesting principal fixes that without changing the UI.
        """
        ticket = secrets.token_urlsafe(24)
        now = time.time()
        with self._sse_ticket_lock:
            for key in [k for k, v in self._sse_tickets.items() if v["exp"] < now]:
                self._sse_tickets.pop(key, None)
            self._sse_tickets[ticket] = {"exp": now + max(5.0, float(ttl_seconds)),
                                         "principal": str(principal or "dashboard")}
        return ticket

    def consume_sse_ticket(self, ticket: str) -> bool:
        """Redeem a ticket exactly once (constant-ish work; no timing oracle)."""
        if not ticket:
            return False
        now = time.time()
        with self._sse_ticket_lock:
            entry = self._sse_tickets.pop(ticket, None)
            return bool(entry) and entry["exp"] >= now

    # -- MCP observability & confirmations ------------------------------------

    def publish_mcp_event(self, kind: str, detail: dict = None, level: str = "info"):
        """One place for MCP-side events: dashboard stream + audit chain + counts."""
        self.telemetry.events.emit(kind, detail or {}, level=level)
        audit_action = str(kind)
        if audit_action.startswith("mcp."):
            outcome = "denied" if ("denied" in audit_action or "expired" in audit_action) else "ok"
            self.telemetry.audit.append(
                audit_action, actor="mcp", target=str((detail or {}).get("requestId")
                                                       or (detail or {}).get("subscriptionId") or ""),
                detail=detail or {}, outcome=outcome,
            )
        self.telemetry.metrics.inc("bridge_mcp_events_total", 1, {"kind": audit_action})
        return {"ok": True, "kind": kind}

    def mcp_dispatcher_take_stream(self, rpc_out) -> dict:
        """See `mcp_core.take_subscription_stream` (shared with the stdio transport)."""
        return take_subscription_stream(rpc_out)

    def confirm_gate_summary(self) -> dict:
        """Gate posture for the *unauthenticated* health endpoint: numbers only,
        never the pending rows (they carry argument previews)."""
        if self.confirm_gate is None:
            return {"mode": "off", "pendingCount": 0, "counters": {}}
        status = self.confirm_gate.status()
        return {
            "version": status["version"],
            "mode": status["mode"],
            "pendingCount": status["pendingCount"],
            "ttlSeconds": status["ttlSeconds"],
            "allowanceSeconds": status["allowanceSeconds"],
            "counters": status["counters"],
        }

    def confirmations_report(self, body: dict = None) -> dict:
        """Status plus the MCP-side answers the dispatcher still owes a client."""
        body = dict(body or {})
        action = (body.get("action") or "status").strip().lower()
        if action in ("approve", "deny"):
            request_id = body.get("requestId") or body.get("id")
            if not request_id:
                raise ValueError(f"{action} needs a requestId")
            responses = {"approve": action == "approve", "note": body.get("note")}
            if action == "approve" and body.get("remember"):
                responses["remember"] = True
            try:
                decision = self.confirm_gate.resolve(
                    request_id, responses,
                    principal=body.get("principal"), source=body.get("source") or "operator",
                )
            except GateError as exc:
                raise ValueError(f"{exc.reason}: {exc.message}") from exc
            self.publish_mcp_event("mcp.confirm." + ("approved" if decision.get("state") == "approved"
                                                     else "denied"),
                                   {**decision, "answeredBy": body.get("answeredBy") or "rest"})
            return {"ok": True, **decision}
        if action == "expire":
            return {"ok": True, "swept": self.confirm_gate.expire_stale()}
        report = self.confirm_gate.status()
        report["ok"] = True
        report["subscriptions"] = self.mcp_dispatcher.subscription_status()
        return report

    # -- multi-studio fleet ---------------------------------------------------

    def _load_fleet(self):
        """Read the pinned Studio and the peer labels.

        v6.1.0 (P1-B4): a truncated or corrupt `fleet.json` was swallowed by
        `except (OSError, ValueError): return`, which silently reset every pin and
        label with no diagnostic — the operator's "active studio" just stopped
        being active. The file is now written atomically (`_save_fleet`), and a
        load that finds a file it cannot parse says so: a `warn` event, a
        `fleetLoadWarning` on the snapshot, and the bad bytes moved aside as
        `fleet.json.corrupt-<ts>` so they can be inspected instead of being
        overwritten by the next save.
        """
        try:
            text = self._fleet_path.read_text(encoding="utf-8")
        except OSError:
            return  # no file yet — a first run has no pins and that is fine
        raw = None
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                raw = parsed
            else:
                raise ValueError(f"expected a JSON object, got {type(parsed).__name__}")
        except ValueError as exc:
            self.fleet_load_warning = f"fleet.json is unreadable ({exc}); pins and labels were reset to defaults"
            try:
                quarantine = self._fleet_path.with_name(
                    f"fleet.json.corrupt-{int(time.time())}")
                os.replace(self._fleet_path, quarantine)
                self.fleet_load_warning += f"; the old file was kept as {quarantine.name}"
            except OSError:
                pass
            self.telemetry.events.emit("fleet.load_failed", {
                "path": str(self._fleet_path), "error": str(exc)[:200],
            }, level="warn")
            return
        self.studio_pin = raw.get("pinned") or None
        labels = raw.get("labels")
        if isinstance(labels, dict):
            self.peer_labels = {str(k): str(v)[:60] for k, v in labels.items()}

    def _save_fleet(self):
        """Write `fleet.json` atomically: temp file in the same directory, then
        `os.replace`, so a crash mid-write cannot leave a truncated file that the
        next start-up would (before v6.1.0) silently treat as "no pins"."""
        payload = json.dumps({"pinned": self.studio_pin, "labels": self.peer_labels},
                             ensure_ascii=False, indent=2)
        temp = self._fleet_path.with_suffix(".json.tmp")
        try:
            self._fleet_path.parent.mkdir(parents=True, exist_ok=True)
            temp.write_text(payload, encoding="utf-8")
            os.replace(temp, self._fleet_path)
        except OSError as exc:
            # Pins are a convenience, not state a job depends on — but failing to
            # persist them is not something to swallow silently any more.
            try:
                temp.unlink()
            except OSError:
                pass
            self.fleet_load_warning = f"fleet.json could not be written ({exc})"
            self.telemetry.events.emit("fleet.save_failed", {
                "path": str(self._fleet_path), "error": str(exc)[:200],
            }, level="warn")

    def fleet_snapshot(self) -> dict:
        """One entry per Studio DataModel the bridge can talk to."""
        with self.lock:
            peers = self._active_peers_unlocked()
            queued_by_peer = {}
            for job_id in self.pending:
                job = self.jobs.get(job_id) or {}
                target = job.get("target_peer")
                if target:
                    queued_by_peer[target] = queued_by_peer.get(target, 0) + 1
            pin = self.studio_pin
            labels = dict(self.peer_labels)
            online_count = sum(1 for p in peers if p["online"])
        studios = []
        pin_online = False
        for p in peers:
            entry = {
                "peerId": p["peerId"],
                "studioId": p["peerId"],
                "label": labels.get(p["peerId"]) or f"{p['place']} ({p['dm']})",
                "dm": p["dm"],
                "place": p["place"],
                "placeId": p["placeId"],
                "gameId": p["gameId"],
                "online": p["online"],
                "ageSeconds": p["ageSeconds"],
                "client": p["client"],
                "playerCount": p["playerCount"],
                "pluginVersion": p["pluginVersion"],
                "studioVersion": p.get("studioVersion") or None,
                "pinned": p["peerId"] == pin,
                "queuedJobs": queued_by_peer.get(p["peerId"], 0),
                "defaultTarget": False,
            }
            if entry["pinned"] and p["online"]:
                pin_online = True
            studios.append(entry)
        # Mark which peer an untargeted job would actually reach.
        if pin_online:
            for entry in studios:
                entry["defaultTarget"] = entry["pinned"] and entry["online"]
        else:
            for entry in studios:
                entry["defaultTarget"] = bool(entry["online"] and entry["dm"] == "edit")
                if entry["defaultTarget"]:
                    break
        return {
            "ok": True,
            "count": len(studios),
            "online": online_count,
            "pinned": pin,
            "pinOnline": pin_online,
            "routing": "pinned" if pin_online else "auto",
            "studios": studios,
            # P1-B4: a pin that vanished because fleet.json was unreadable used to
            # be indistinguishable from a pin nobody ever set.
            "fleetLoadWarning": self.fleet_load_warning,
            "pluginAuth": self.plugin_auth_summary(),
            "hint": (
                "Target one with peerId on any tool, or POST /api/studios "
                "{\"action\":\"set_active\",\"peerId\":\"...\"} to make it the default."
            ),
        }

    def set_active_peer(self, peer_id: str = None, place_id: int = None) -> dict:
        with self.lock:
            peers = self._active_peers_unlocked()
            chosen = None
            if peer_id:
                chosen = next((p for p in peers if p["peerId"] == peer_id), None)
                if not chosen:
                    raise KeyError(f"No connected Studio with peerId {peer_id!r}")
            elif place_id:
                chosen = next((p for p in peers if p["placeId"] == int(place_id) and p["online"]), None) \
                    or next((p for p in peers if p["placeId"] == int(place_id)), None)
                if not chosen:
                    raise KeyError(f"No connected Studio on placeId {place_id}")
            else:
                raise ValueError("set_active needs peerId or placeId")
            self.studio_pin = chosen["peerId"]
            self._save_fleet()
        self.telemetry.audit.append("fleet.set_active", actor="operator",
                                    detail={"peerId": chosen["peerId"], "place": chosen["place"]})
        return {"ok": True, "active": chosen["peerId"], "place": chosen["place"], "dm": chosen["dm"]}

    def clear_active_peer(self) -> dict:
        with self.lock:
            previous = self.studio_pin
            self.studio_pin = None
            self._save_fleet()
        if previous:
            self.telemetry.audit.append("fleet.clear_active", actor="operator", detail={"previous": previous})
        return {"ok": True, "active": None, "previous": previous}

    def label_peer(self, peer_id: str, label: str = None) -> dict:
        with self.lock:
            peers = self._active_peers_unlocked()
            if not any(p["peerId"] == peer_id for p in peers):
                raise KeyError(f"No connected Studio with peerId {peer_id!r}")
            if label:
                self.peer_labels[peer_id] = str(label)[:60]
            else:
                self.peer_labels.pop(peer_id, None)
            self._save_fleet()
            saved = self.peer_labels.get(peer_id)
        return {"ok": True, "peerId": peer_id, "label": saved}

    def fleet_action(self, payload: dict = None) -> dict:
        body = dict(payload or {})
        action = (body.get("action") or "list").lower()
        if action in ("list", "status"):
            return self.fleet_snapshot()
        if self.read_only:
            raise PermissionError("Blocked by Read-Only Inspector mode: fleet changes are disabled.")
        if action in ("set_active", "pin", "activate"):
            return self.set_active_peer(body.get("peerId") or body.get("peer_id"),
                                        body.get("placeId") or body.get("place_id"))
        if action in ("clear_active", "unpin"):
            return self.clear_active_peer()
        if action == "label":
            return self.label_peer(body.get("peerId") or body.get("peer_id"), body.get("label"))
        raise ValueError(f"Unknown fleet action: {action}")

    BROADCAST_TOOL_KINDS = {
        "ping_studio": ("ping", {}),
        "get_studio_state": ("studio_state", {}),
        "survey_place": ("survey", {"includeSource": False}),
        "inspect_instance": ("inspect", {"depth": 2}),
        "script_read": ("read_script", {}),
        "get_console_output": ("get_console", {}),
    }

    def broadcast(self, kind: str = "ping", payload: dict = None, timeout: float = 20.0,
                  dm: str = None, tool: str = None) -> dict:
        """Fan one read-only job out to every online Studio and collect per-peer results."""
        if tool:
            mapped = self.BROADCAST_TOOL_KINDS.get(tool)
            if not mapped:
                raise ValueError(f"broadcast does not know tool {tool!r}; use one of "
                                 f"{', '.join(self.BROADCAST_TOOL_KINDS)}")
            kind, defaults = mapped
            payload = {**defaults, **(payload or {})}
        if kind not in self.BROADCAST_KINDS:
            raise ValueError(
                f"broadcast only runs read-only kinds ({', '.join(self.BROADCAST_KINDS)}); "
                f"refusing {kind!r}"
            )
        with self.lock:
            targets = [p for p in self._active_peers_unlocked()
                       if p["online"] and (not dm or dm == "auto" or p["dm"] == dm)]
        if not targets:
            return {"ok": False, "reason": "no_peer", "error": "No online Studio to broadcast to.",
                    "kind": kind, "results": []}

        started = _now()
        submitted = []
        for peer in targets:
            try:
                job, event = self.enqueue_job(kind=kind, payload=payload, note=f"broadcast:{kind}",
                                              peer_id=peer["peerId"], timeout=max(10.0, timeout))
            except Exception as exc:  # noqa: BLE001 - one bad peer must not kill the fan-out
                submitted.append({"peer": peer, "job": None, "event": None, "error": str(exc)})
                continue
            submitted.append({"peer": peer, "job": job, "event": event, "error": None})

        deadline = time.monotonic() + max(1.0, timeout)
        results = []
        for item in submitted:
            peer, job, event, error = item["peer"], item["job"], item["event"], item["error"]
            row = {
                "peerId": peer["peerId"],
                "place": peer["place"],
                "placeId": peer["placeId"],
                "dm": peer["dm"],
                "label": self.peer_labels.get(peer["peerId"]) or f"{peer['place']} ({peer['dm']})",
            }
            if job is None:
                row.update({"ok": False, "status": "error", "error": error})
                results.append(row)
                continue
            event.wait(timeout=max(0.1, deadline - time.monotonic()))
            with self.lock:
                finished = dict(self.jobs.get(job["id"]) or job)
            row.update({
                "jobId": finished.get("id"),
                "status": finished.get("status"),
                "ok": finished.get("status") == "done" and bool(finished.get("ok", True)),
                "durationMs": finished.get("duration_ms"),
                "result": finished.get("result"),
                "error": finished.get("error"),
            })
            results.append(row)

        done = sum(1 for r in results if r.get("ok"))
        summary = {
            "ok": done > 0,
            "kind": kind,
            "peers": len(results),
            "succeeded": done,
            "failed": len(results) - done,
            "elapsedMs": round((_now() - started) * 1000.0, 1),
            "results": results,
        }
        self.telemetry.events.emit("fleet.broadcast", {"kind": kind, "peers": len(results), "ok": done})
        return summary

    # -- peer tracking -------------------------------------------------------

    def note_plugin_auth_rejection(self, status: int, path: str, fingerprint: str = None):
        """Count a Studio-plugin poll/result rejected by `_require`.

        The plugin authenticates with the token baked in by setup.py;
        when that token no longer matches this bridge (setup.py run
        from a different folder, token rotated), every poll 401s
        *before* `record_poll`, so the registry stays empty and every
        surface reads as a plain 'no peer'. Recording the rejections
        lets health/state/diagnose name the actual cause.
        """
        presented = str(fingerprint or "").strip().lower()
        if not (len(presented) == 8 and all(c in "0123456789abcdef" for c in presented)):
            presented = None
        with self.lock:
            self.plugin_auth_rejections += 1
            self.plugin_auth_last_at = _now()
            self.plugin_auth_last_status = int(status)
            self.plugin_auth_last_path = str(path)
            if presented:
                self.plugin_auth_last_fingerprint = presented

    def plugin_auth_summary(self) -> dict:
        """Rejected plugin poll/result attempts since bridge start.

        Cumulative by design (an intermittent stale-token plugin must
        not vanish from diagnostics the moment a good peer polls);
        `lastAt` carries the recency. Plain int/reference reads — safe
        with or without the caller's lock.
        """
        expected = token_fingerprint(self.token) if self.token else None
        presented = self.plugin_auth_last_fingerprint
        return {
            "rejections": self.plugin_auth_rejections,
            "lastAt": self.plugin_auth_last_at,
            "lastStatus": self.plugin_auth_last_status,
            "lastPath": self.plugin_auth_last_path,
            # F1: presented-vs-expected fingerprints. Diagnostic only; the
            # presented value arrives on requests that already failed auth
            # and is never consulted by any auth decision.
            "lastPresentedFingerprint": presented,
            "expectedFingerprint": expected,
            "fingerprintMatches": (presented == expected) if (presented and expected) else None,
        }

    # -- F2 async self-test tasks (2026-12-27) --------------------------------
    # The dashboard used to hold GET /api/self-test open for minutes. These
    # tasks run the same single-flight self-test on a daemon thread behind
    # POST /api/self-test/start + GET /api/tasks/<id> polling instead. Cancel
    # is cooperative: it sets the owning run's cancel event, which the suite
    # stage polls while waiting on the child process (and honours between
    # stages). A task whose thread is merely *waiting* on someone else's
    # single-flight run reports cancelled immediately; its thread exits when
    # that run finishes without resurrecting the task.

    def _prune_async_tasks_locked(self, now: float, keep: str = None):
        for stale_id in [t for t, tk in self.async_tasks.items()
                         if tk["status"] != "working" and t != keep and now - tk["updatedAt"] > 3600]:
            del self.async_tasks[stale_id]

    @staticmethod
    def _async_task_view_locked(task: dict) -> dict:
        return {k: task[k] for k in ("taskId", "kind", "status", "statusMessage",
                                     "createdAt", "updatedAt", "result", "error")}

    def async_task_view(self, task_id: str):
        with self._async_task_lock:
            task = self.async_tasks.get(task_id)
            if not task:
                return None
            self._prune_async_tasks_locked(_now(), keep=task_id)
            return self._async_task_view_locked(task)

    def async_tasks_list(self) -> list:
        with self._async_task_lock:
            self._prune_async_tasks_locked(_now())
            ordered = sorted(self.async_tasks.values(), key=lambda t: t["createdAt"])
            return [self._async_task_view_locked(task) for task in ordered]

    def start_self_test_task(self, include_studio_smoke: bool = True, timeout: int = 600) -> dict:
        task_id = "selftest-" + uuid.uuid4().hex[:16]
        now = _now()
        task = {
            "taskId": task_id, "kind": "self_test", "status": "working",
            "statusMessage": "Running bridge self-test...",
            "createdAt": now, "updatedAt": now,
            "cancelEvent": threading.Event(), "result": None, "error": None,
        }
        with self._async_task_lock:
            self._prune_async_tasks_locked(now)
            self.async_tasks[task_id] = task

        def worker():
            result = None
            error = None
            try:
                result = run_bridge_self_test(
                    self.mcp_client, include_studio_smoke=include_studio_smoke,
                    timeout=timeout, cancel_event=task["cancelEvent"])
            except Exception as exc:  # noqa: BLE001 - the task must reach a terminal state
                error = str(exc)
            with self._async_task_lock:
                current = self.async_tasks.get(task_id) or task
                if current["status"] != "cancelled":
                    if result is not None and result.get("cancelled"):
                        current["status"] = "cancelled"
                        current["result"] = result
                        current["statusMessage"] = "Self-test cancelled."
                    elif result is not None:
                        current["status"] = "completed"
                        current["result"] = result
                        current["statusMessage"] = "Self-test finished."
                    else:
                        current["status"] = "failed"
                        current["error"] = error or "self-test crashed"
                        current["statusMessage"] = "Self-test failed to run."
                    current["updatedAt"] = _now()

        threading.Thread(target=worker, daemon=True, name="arena-self-test-task").start()
        return self.async_task_view(task_id)

    def cancel_async_task(self, task_id: str):
        with self._async_task_lock:
            task = self.async_tasks.get(task_id)
            if not task:
                return None
            if task["status"] == "working":
                task["cancelEvent"].set()
                task["status"] = "cancelled"
                task["statusMessage"] = "Cancellation requested; stopping the suite child process."
                task["updatedAt"] = _now()
        return self.async_task_view(task_id)

    # -- A2 session recorder (2026-12-27) -------------------------------------
    # Opt-in (POST /api/recording or ARENA_RECORD_SESSION=1|path). Writes one
    # JSON object per line: poll / job_queued / job_handed / job_result with
    # relative timestamps. Payloads, result bodies and tokens never enter an
    # event; replay only needs kinds, dms and ok flags to re-drive the same
    # bridge-side protocol sequence against a fake peer.

    def _record_event(self, event_type: str, **fields):
        rec = self._recorder
        if not rec["enabled"]:
            return
        with rec["lock"]:
            if not rec["enabled"]:
                return
            rec["seq"] += 1
            event = {"seq": rec["seq"],
                     "t": round(time.monotonic() - rec["startedMono"], 3),
                     "type": event_type}
            event.update(fields)
            if rec["handle"] is not None:
                rec["handle"].write(json.dumps(event, default=str) + "\n")
                rec["handle"].flush()
            rec["events"] += 1

    def recording_status(self) -> dict:
        rec = self._recorder
        with rec["lock"]:
            return {"enabled": rec["enabled"], "file": rec["file"],
                    "events": rec["events"], "startedAt": rec["startedAt"]}

    def start_recording(self, file_path=None) -> dict:
        rec = self._recorder
        with rec["lock"]:
            if rec["enabled"]:
                return {"enabled": True, "file": rec["file"],
                        "events": rec["events"], "startedAt": rec["startedAt"],
                        "alreadyRecording": True}
            target = Path(file_path) if file_path else (
                HERE / "recordings" / ("session-%s.jsonl" % time.strftime("%Y%m%d-%H%M%S")))
            target.parent.mkdir(parents=True, exist_ok=True)
            handle = target.open("a", encoding="utf-8")
            rec.update(enabled=True, startedAt=_now(), startedMono=time.monotonic(),
                       events=0, seq=0, file=str(target), handle=handle)
        self._record_event("session_start", bridgeVersion=VERSION)
        return self.recording_status()

    def stop_recording(self) -> dict:
        rec = self._recorder
        with rec["lock"]:
            if not rec["enabled"]:
                return {"enabled": False, "file": rec["file"], "events": rec["events"],
                        "startedAt": rec["startedAt"], "stopped": False}
            handle = rec["handle"]
            rec["enabled"] = False
            rec["handle"] = None
        if handle is not None:
            handle.close()
        return {"enabled": False, "file": rec["file"], "events": rec["events"],
                "startedAt": rec["startedAt"], "stopped": True}

    def record_poll(self, qs: dict) -> dict:
        now = _now()
        peer_id = (qs.get("peer", [""])[0] or "").strip()
        dm = (qs.get("dm", ["edit"])[0] or "edit").strip().lower()
        place = qs.get("place", ["unknown"])[0]
        raw_pid = qs.get("placeId", ["0"])[0]
        try:
            place_id = int(raw_pid)
        except ValueError:
            place_id = 0
        raw_gid = qs.get("gameId", ["0"])[0]
        try:
            game_id = int(raw_gid)
        except ValueError:
            game_id = 0
        plugin_ver = qs.get("pv", ["2.0"])[0]
        studio_ver = qs.get("sv", [""])[0]
        client_kind = qs.get("client", ["studio"])[0]
        has_client = qs.get("hasClient", ["0"])[0] in ("1", "true", "yes")
        try:
            players = int(qs.get("players", ["0"])[0])
        except ValueError:
            players = 0

        if not peer_id:
            peer_id = f"{dm}-legacy-{place_id}"

        goodbye = qs.get("goodbye", ["0"])[0] in ("1", "true", "yes")
        with self.poll_cv:
            existing = self.peers.get(peer_id, {})
            if goodbye:
                if peer_id in self.peers:
                    self.peers[peer_id]["lastPoll"] = now - (PEER_ONLINE_WINDOW + 1.0)
                    self.peers[peer_id]["evicted"] = True
                self.poll_cv.notify_all()
                return {
                    "peerId": peer_id,
                    "dm": dm,
                    "place": place,
                    "placeId": place_id,
                    "goodbye": True,
                }
            info = {
                "peerId": peer_id,
                "dm": dm,
                "place": place,
                "placeId": place_id,
                "gameId": game_id,
                "pluginVersion": plugin_ver,
                "studioVersion": studio_ver,
                "client": client_kind,
                "hasClient": has_client,
                "playerCount": players,
                "polls": existing.get("polls", 0) + 1,
                "firstSeen": existing.get("firstSeen", now),
                "lastPoll": now,
                "evicted": False,
            }
            self.peers[peer_id] = info
            return dict(info)

    def evict_playtest_peers(self, reason: str = "playtest_stopped") -> dict:
        """Immediately mark runtime (`server` / `client`) peers offline and cancel queued runtime jobs."""
        evicted_peers = 0
        cancelled_jobs = 0
        with self.poll_cv:
            now = _now()
            for _pid, pinfo in list(self.peers.items()):
                if pinfo.get("dm") in ("server", "client"):
                    busy = any(j.get("status") == "running" and j.get("claimedBy") == _pid for j in self.jobs.values())
                    if busy:
                        # A peer cannot heartbeat while its synchronous handler is running.
                        # Do not evict that worker mid-job; let its result or job watchdog decide.
                        continue
                    if (now - pinfo.get("lastPoll", 0.0)) < PEER_ONLINE_WINDOW and not pinfo.get("evicted"):
                        evicted_peers += 1
                    pinfo["lastPoll"] = now - (PEER_ONLINE_WINDOW + 1.0)
                    pinfo["evicted"] = True
            for jid in list(self.pending):
                job = self.jobs.get(jid)
                if job and job.get("status") == "queued" and job.get("target_dm") in ("server", "client"):
                    try:
                        self.pending.remove(jid)
                    except ValueError:
                        pass
                    job["status"] = "cancelled"
                    job["ok"] = False
                    job["error"] = f"Playtest stopped ({reason})"
                    job["finished"] = now
                    evt = self.job_events.get(jid)
                    if evt:
                        evt.set()
                    cancelled_jobs += 1
            self.poll_cv.notify_all()
        if evicted_peers or cancelled_jobs:
            self.telemetry.events.emit("playtest.evicted", {
                "evictedPeers": evicted_peers,
                "cancelledJobs": cancelled_jobs,
                "reason": reason,
            })
        return {
            "ok": True,
            "evictedPeers": evicted_peers,
            "cancelledJobs": cancelled_jobs,
            "reason": reason,
        }

    def _active_peers_unlocked(self) -> list:
        now = _now()
        stale_ids = [
            pid for pid, p in self.peers.items()
            if (now - p["lastPoll"]) > 120.0
        ]
        for pid in stale_ids:
            self.peers.pop(pid, None)

        out = []
        for p in self.peers.values():
            age = round(now - p["lastPoll"], 2)
            entry = dict(p)
            active_job = next((j for j in self.jobs.values()
                               if j.get("status") == "running" and j.get("claimedBy") == p.get("peerId")), None)
            entry["ageSeconds"] = age
            entry["busy"] = active_job is not None
            if active_job:
                entry["currentJobId"] = active_job.get("id")
                entry["online"] = True
            else:
                entry["online"] = age < PEER_ONLINE_WINDOW
            out.append(entry)
        order = {"edit": 0, "server": 1, "client": 2}
        out.sort(key=lambda x: (not x["online"], order.get(x["dm"], 9), x["peerId"]))
        return out

    def legacy_studio_summary_unlocked(self):
        peers = self._active_peers_unlocked()
        online_peers = [p for p in peers if p["online"]]
        primary = online_peers[0] if online_peers else (peers[0] if peers else None)
        if not primary:
            return False, {
                "last_poll": 0,
                "place": None,
                "place_id": None,
                "client": None,
                "polls": 0,
                "plugin_version": None,
            }
        return bool(online_peers), {
            "last_poll": primary["lastPoll"],
            "place": primary["place"],
            "place_id": primary["placeId"],
            "client": primary["client"],
            "polls": sum(p["polls"] for p in peers),
            "plugin_version": primary["pluginVersion"],
            "dm": primary["dm"],
            "peer_id": primary["peerId"],
        }

    # -- job routing & matching ----------------------------------------------

    # Read-only job kinds that are safe to fan out across every open Studio.
    BROADCAST_KINDS = (
        "ping", "studio_state", "survey", "inspect", "search_tree", "get_properties",
        "compare_instances", "read_script", "read_scripts", "get_console", "snapshot_list",
    )

    def _peer_matches_job_unlocked(self, peer: dict, job: dict) -> bool:
        req_peer = job.get("target_peer")
        if req_peer and peer["peerId"] != req_peer:
            return False
        if not req_peer and job.get("target_dm") in (None, "", "auto") and not job.get("place_id"):
            # An explicitly pinned Studio wins over "any edit peer", but only
            # while it is actually online — a closed Studio must not stall work.
            pin = self.studio_pin
            if pin:
                pinned = next((p for p in self._active_peers_unlocked()
                               if p["peerId"] == pin and p["online"]), None)
                if pinned and peer["peerId"] != pin:
                    return False

        req_place = job.get("place_id")
        if req_place and peer["placeId"] != int(req_place):
            return False

        target_dm = job.get("target_dm") or "auto"
        peer_dm = peer["dm"]

        if target_dm == "auto":
            online = [p for p in self._active_peers_unlocked() if p["online"]]
            has_edit = any(p["dm"] == "edit" for p in online)
            if has_edit:
                return peer_dm == "edit"
            return True

        if target_dm == "edit":
            return peer_dm == "edit"

        if target_dm == "server":
            return peer_dm == "server"

        if target_dm == "client":
            if peer_dm == "client":
                return True
            if peer_dm == "server":
                return True
            return False

        return True

    def poll_for_job(self, peer_info: dict, wait_seconds: float = 8.0):
        deadline = time.monotonic() + wait_seconds
        with self.poll_cv:
            while True:
                p_entry = self.peers.get(peer_info["peerId"])
                if not p_entry or p_entry.get("evicted"):
                    return None
                if self.queue_paused:
                    # Keep the peer alive (lastPoll still updates) but hand out nothing.
                    p_entry["lastPoll"] = _now()
                    if self.poll_cv.wait(timeout=max(0.1, min(0.5, deadline - time.monotonic()))):
                        continue
                    if time.monotonic() >= deadline:
                        return None
                    continue
                p_entry["lastPoll"] = _now()
                best = None
                for job_id in list(self.pending):
                    job = self.jobs.get(job_id)
                    if not job or job["status"] != "queued":
                        self.pending.remove(job_id)
                        continue
                    if not self._peer_matches_job_unlocked(peer_info, job):
                        continue
                    # Priority first, then FIFO, so a critical agent probe is not
                    # stuck behind a long bulk-build job from another agent.
                    rank = (int(job.get("priority", 5)), job.get("created", 0))
                    if best is None or rank < best[0]:
                        best = (rank, job_id)
                if best is not None:
                    job_id = best[1]
                    job = self.jobs[job_id]
                    self.pending.remove(job_id)
                    job["status"] = "running"
                    job["claimed"] = _now()
                    job["claimedBy"] = peer_info["peerId"]
                    job["dm"] = peer_info["dm"]
                    job["attempts"] = int(job.get("attempts") or 0) + 1
                    self.telemetry.events.emit("job.claim", {
                        "id": job["id"], "type": job["type"], "peer": peer_info["peerId"],
                        "priority": job.get("priority", 5),
                    })
                    self._record_event("job_handed", jobId=job["id"], kind=job["type"],
                                       peer=peer_info["peerId"], dm=peer_info["dm"])
                    return {
                        "id": job["id"],
                        "type": job["type"],
                        "payload": job["payload"],
                    }

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self.poll_cv.wait(timeout=min(remaining, 0.5))

    # -- enqueue / complete / cancel -----------------------------------------

    MUTATING_JOB_TYPES = {
        "run_luau", "require_fresh", "build", "write_script", "batch_write", "multi_edit",
        "scatter_props",
        "find_replace_scripts", "set_properties", "mass_set_properties",
        "clone_instance", "reparent_instance", "delete", "attributes",
        "tags", "selection", "camera", "history", "terrain",
        "insert_asset", "import_image", "playtest", "open_script",
        # v5.4 playtest surface: synthetic input drives the live game and the
        # native test runner writes a temporary Script, so both are mutations.
        "virtual_input", "device_simulator", "studio_tests",
    }

    def _rest_confirmation_block(self, kind: str, payload: dict, principal: str,
                                 confirmation: dict) -> dict:
        """Enforce the MRTR gate on the REST enqueue path (v6.1.0).

        `--require-confirm` used to wrap only the MCP `tools/call` path, so a
        write-scoped token could enqueue `run_luau` over `POST /api/jobs`. This
        mirrors `MCPDispatcher._gate_pre`: same tool mapping (`job_tool_name`),
        same read-only oracle (`is_tool_call_read_only`), same modes.

        Returns None when the job may proceed, otherwise an error dict that
        carries the pending `requestId` so the caller can approve out-of-band
        and retry.
        """
        gate = self.confirm_gate
        if not gate.enabled:
            return None
        tool = job_tool_name(kind)
        if not tool:
            # Internal job kinds with no tool of their own: fail closed unless
            # the kind is a known read. `get_tree`/`hash_scripts` are reads.
            if gate.mode != "all" and job_kind_is_read_only(kind, payload):
                return None
            tool = kind
        spec = TOOL_MAP.get(tool) or {}
        annotations = spec.get("annotations") or {}
        # Modes `write`/`destructive`: a read-only action of a write tool passes,
        # but the operator-curated destructive set still applies. Mode `all`
        # gates everything, reads included — same as `_gate_pre`.
        if gate.mode != "all" and job_kind_is_read_only(kind, payload):
            if tool not in CONFIRM_GATED_TOOLS and not annotations.get("destructiveHint"):
                return None
        if not gate.requires(tool, annotations, payload):
            return None
        principal = principal or "rest"
        if gate.allowance_active(tool, principal):
            return None

        confirmation = confirmation if isinstance(confirmation, dict) else {}
        state_token = confirmation.get("stateToken")
        request_id = confirmation.get("requestId")
        digest = canonical_digest(tool, payload)

        if state_token:
            try:
                parsed = gate.parse_state(state_token)
            except GateError as exc:
                return {"error": f"{exc.reason}: {exc.message}", "requestId": request_id}
            if parsed.get("dig") != digest:
                return {
                    "error": "digest_mismatch: the confirmation was issued for a different call.",
                    "requestId": parsed.get("id"),
                }
            request_id = parsed.get("id")
            rec = gate.pending(request_id)
            if rec is None:
                return {"error": "unknown_request: that confirmation is no longer pending.",
                        "requestId": request_id}
            if not self._gate_principal_ok(rec.principal, principal):
                return {"error": "principal_mismatch: that confirmation belongs to a different caller.",
                        "requestId": request_id}
            try:
                decided = gate.take_decision(request_id, principal)
            except GateError as exc:
                return {"error": f"{exc.reason}: {exc.message}", "requestId": request_id}
            if decided is None:
                return {
                    "error": (
                        f"confirmation {request_id} is still pending. An operator must approve it "
                        "(`arena_studio.py approve <id>`, POST /api/confirmations, or the Ops console) "
                        "before this job can be enqueued."
                    ),
                    "requestId": request_id,
                    "expiresAt": rec.public().get("expiresAt"),
                }
            if not decided.get("approved"):
                return {"error": "denied: an operator declined this confirmation.",
                        "requestId": request_id}
            return None

        if request_id:
            try:
                decided = gate.take_decision(request_id, principal)
            except GateError as exc:
                return {"error": f"{exc.reason}: {exc.message}", "requestId": request_id}
            if decided is None:
                rec = gate.pending(request_id)
                if rec is None:
                    return {"error": "unknown_request: no such confirmation is pending.",
                            "requestId": request_id}
                return {
                    "error": f"confirmation {request_id} is still pending; an operator must answer it first.",
                    "requestId": request_id,
                    "expiresAt": rec.public().get("expiresAt"),
                }
            if not decided.get("approved"):
                return {"error": "denied: an operator declined this confirmation.", "requestId": request_id}
            return None

        rec = gate.request(tool, payload, principal, danger_keys_in(payload))
        return {
            "error": (
                f"confirmation required for '{tool}'. Approve it with "
                f"`arena_studio.py approve {rec.id}` (or POST /api/confirmations), then retry "
                "this request with the same body plus `\"confirmation\": {\"requestId\": ...}`."
            ),
            "requestId": rec.id,
            "expiresAt": rec.public().get("expiresAt"),
        }

    @staticmethod
    def _gate_principal_ok(recorded_principal: str, principal: str) -> bool:
        """A REST caller may only spend its own confirmation (self-approval ban).

        v6.1.0: this used to `from confirm_gate import same_principal`, which is
        a `ConfirmGate` *staticmethod*, not a module-level name — so the branch
        that compares principals (a `confirmation.stateToken` retry) raised
        ImportError instead of enforcing the self-approval ban.
        """
        return ConfirmGate.same_principal(recorded_principal, principal)

    def enqueue_job(
        self,
        kind: str,
        payload=None,
        note: str = None,
        dm: str = None,
        peer_id: str = None,
        place_id: int = None,
        idempotency_key: str = None,
        priority: int = 5,
        max_retries: int = 0,
        timeout: float = None,
        trace: dict = None,
        actor: dict = None,
        confirmation: dict = None,
        principal: str = None,
        gate_cleared: bool = False,
    ):
        payload_dict = dict(payload or {}) if isinstance(payload, dict) else {}

        if self.read_only:
            read_sub_ok = (
                (kind == "attributes" and payload_dict.get("action") == "get")
                or (kind == "tags" and payload_dict.get("action") in ("list_all", "find_tagged", "get"))
                or (kind == "selection" and payload_dict.get("action") == "get")
                or (kind == "camera" and payload_dict.get("action") == "get")
                or (kind == "history" and payload_dict.get("action") == "status")
                or (kind == "terrain" and payload_dict.get("action") == "materials")
                or (kind == "playtest" and payload_dict.get("action") == "status")
                or (kind == "open_script" and payload_dict.get("listOnly") is True)
                or (kind == "find_replace_scripts" and payload_dict.get("dryRun") is True)
                or (kind == "device_simulator" and payload_dict.get("action") in ("status", "list"))
            )
            if not (isinstance(kind, str) and kind in READ_ONLY_JOB_TYPES) and not read_sub_ok:
                raise PermissionError(
                    f"Bridge is running in --read-only Inspector mode; job '{kind}' is blocked."
                )

        effective_dm = (dm or payload_dict.get("_targetDm") or "auto").lower()
        if effective_dm == "client":
            payload_dict["_targetDm"] = "client"

        effective_place = place_id if place_id is not None else self.guard_place_id

        priority = max(0, min(int(priority if priority is not None else 5), 9))
        max_retries = max(0, min(int(max_retries or 0), 5))
        idempotency_key = (idempotency_key or "").strip()[:200] or None

        with self.poll_cv:
            now = _now()
            # Purge idempotency keys older than an hour so the map stays bounded.
            if len(self.idempotency) > 512:
                for key in [k for k, v in self.idempotency.items() if now - v.get("ts", 0) > 3600]:
                    self.idempotency.pop(key, None)

            if idempotency_key:
                prior = self.idempotency.get(idempotency_key)
                prior_job = self.jobs.get(prior["id"]) if prior else None
                if prior_job and prior_job.get("status") not in ("error", "cancelled"):
                    prior_job["deduplicated"] = int(prior_job.get("deduplicated") or 0) + 1
                    self.telemetry.metrics.inc("bridge_job_dedupe_total", 1, {"type": kind})
                    self.telemetry.events.emit("job.dedupe", {
                        "id": prior_job["id"], "type": kind, "key": idempotency_key,
                    })
                    return prior_job, self.job_events.setdefault(prior_job["id"], threading.Event())

            # v6.1.0 (P0-S1): the human-in-the-loop gate is enforced here, at the
            # single shared chokepoint, so `POST /api/jobs` cannot bypass what
            # `/mcp` `tools/call` enforces. Deduplicated retries skip the gate, and
            # so does an MCP call the dispatcher has already gated (`gate_cleared`
            # is set from the thread-local call context, never from a request body).
            if not gate_cleared:
                block = self._rest_confirmation_block(kind, payload_dict, principal, confirmation)
                if block:
                    raise ConfirmationRequired(block)

            jid = uuid.uuid4().hex[:12]
            done_evt = threading.Event()
            job = {
                "id": jid,
                "type": kind,
                "payload": payload_dict,
                "note": note,
                "target_dm": effective_dm,
                "target_peer": peer_id,
                "place_id": effective_place,
                "dm": None,
                "claimedBy": None,
                "status": "queued",
                "created": now,
                "claimed": None,
                "finished": None,
                "duration_ms": None,
                "ok": None,
                "result": None,
                "error": None,
                "logs": [],
                "priority": priority,
                "maxRetries": max_retries,
                "retries": 0,
                "attempts": 0,
                "timeout": float(timeout) if timeout else None,
                "idempotencyKey": idempotency_key,
                "deduplicated": 0,
                # v5.4.0 provenance: which MCP caller (and which of its spans)
                # caused this job. Absent for REST/CLI callers.
                "trace": dict(trace) if isinstance(trace, dict) and trace else None,
                "actor": dict(actor) if isinstance(actor, dict) and actor else None,
            }
            self.jobs[jid] = job
            self.job_events[jid] = done_evt
            self.pending.append(jid)
            self.history.append(jid)
            if idempotency_key:
                self.idempotency[idempotency_key] = {"id": jid, "ts": now}
            while len(self.jobs) > 600:
                oldest = next(iter(self.jobs))
                if oldest == jid:
                    break
                self.jobs.pop(oldest, None)
                self.job_events.pop(oldest, None)
            self.telemetry.metrics.inc("bridge_jobs_enqueued_total", 1, {"type": kind})
            self.telemetry.events.emit("job.enqueue", {
                "id": jid, "type": kind, "dm": effective_dm, "priority": priority,
                "note": note, "idempotencyKey": idempotency_key,
            })
            self._record_event("job_queued", jobId=jid, kind=kind, dm=effective_dm,
                               targetPeer=peer_id, priority=priority)
            if kind in self.MUTATING_JOB_TYPES:
                self.telemetry.audit.append(
                    "job.enqueue", actor=note or "agent", target=jid,
                    detail={"type": kind, "dm": effective_dm, "priority": priority},
                )
            self.poll_cv.notify_all()
            return job, done_evt

    TRANSIENT_ERROR_HINTS = (
        "timeout", "timed out", "time-out", "peer", "disconnect", "connection",
        "econn", "temporarily", "busy", "try again", "socket", "network",
        "unknown job type", "not ready",
    )

    def _is_transient_error(self, body: dict, job: dict) -> bool:
        if body.get("retryable") is True:
            return True
        message = str(body.get("error") or "").lower()
        if not message:
            return False
        return any(hint in message for hint in self.TRANSIENT_ERROR_HINTS)

    def complete_job(self, body: dict) -> bool:
        jid = body.get("id")
        with self.poll_cv:
            job = self.jobs.get(jid)
            if not job:
                return False
            now = _now()
            ok = bool(body.get("ok"))
            if not ok and int(job.get("retries") or 0) < int(job.get("maxRetries") or 0) \
                    and self._is_transient_error(body, job):
                job["retries"] = int(job.get("retries") or 0) + 1
                # v6.1.0 (P1-B1): this line used to read
                # `job["attempts"] = int(job.get("attempts") or 0)` — it looked
                # like an increment and was not, so `attempts` and `retries`
                # drifted apart and any monitoring built on `attempts` lied.
                # `attempts` belongs to the claim path alone (`poll_for_job`);
                # `retries` counts transient re-answers. One owner per counter.
                job["status"] = "queued"
                job["claimedBy"] = None
                job["claimed"] = None
                job["error"] = None
                job["note"] = (job.get("note") or "") + f" [retry {job['retries']}: {str(body.get('error'))[:120]}]"
                if jid not in self.pending:
                    self.pending.append(jid)
                self.telemetry.metrics.inc("bridge_job_retries_total", 1, {"type": job["type"]})
                self.telemetry.events.emit("job.retry", {
                    "id": jid, "type": job["type"], "retry": job["retries"],
                    "error": str(body.get("error"))[:200],
                }, level="warn")
                self._record_event("job_result", jobId=jid, kind=job["type"], ok=False,
                                   error=str(body.get("error") or "")[:200],
                                   durationMs=None, terminal=False)
                self.poll_cv.notify_all()
                return True

            job["status"] = "done" if ok else "error"
            job["ok"] = ok
            job["result"] = body.get("result")
            job["error"] = body.get("error")
            job["logs"] = body.get("logs") or []
            if body.get("peerId"):
                job["claimedBy"] = body["peerId"]
            if body.get("dm"):
                job["dm"] = body["dm"]
            job["finished"] = now
            start_t = job.get("claimed") or job["created"]
            job["duration_ms"] = round((now - start_t) * 1000, 1)
            self._record_event("job_result", jobId=jid, kind=job["type"], ok=ok,
                               error=str(job.get("error") or "")[:200] or None,
                               durationMs=job["duration_ms"], terminal=True)
            # The plugin just answered for this peer, which is proof of
            # liveness. During a long job the peer cannot poll, so its
            # lastPoll ages past PEER_ONLINE_WINDOW; the moment the job
            # settles the peer would read offline and an immediate
            # follow-up submit would hit a no_peer gap until the next poll
            # arrives. Touch lastPoll here (same discipline as poll_for_job)
            # so the peer is routable again the instant its job settles.
            settled_by = body.get("peerId") or job.get("claimedBy")
            if settled_by and settled_by in self.peers:
                self.peers[settled_by]["lastPoll"] = now
            evt = self.job_events.get(jid)
            if job.get("type") == "playtest" and isinstance(job.get("payload"), dict):
                if job["payload"].get("action") in ("stop", "force_stop", "cleanup"):
                    self.evict_playtest_peers(reason="playtest_job_completed")
            self.telemetry.record_job(job)
            if not ok:
                audit_entry = self.telemetry.audit.append(
                    "job.error", actor=job.get("claimedBy") or "studio", target=jid,
                    detail={"type": job["type"], "error": str(job.get("error"))[:300]}, outcome="error",
                )
                job["auditSeq"] = audit_entry.get("seq")
            if evt:
                evt.set()
            return True

    def cancel_job(self, jid: str) -> dict:
        with self.lock:
            job = self.jobs.get(jid)
            if not job:
                raise KeyError(f"Unknown job id: {jid}")
            if job["status"] == "queued":
                try:
                    self.pending.remove(jid)
                except ValueError:
                    pass
                job["status"] = "cancelled"
                job["ok"] = False
                job["error"] = "Cancelled before execution"
                job["finished"] = _now()
                evt = self.job_events.get(jid)
                if evt:
                    evt.set()
            return dict(job)

    def clear_queue(self) -> int:
        count = 0
        with self.lock:
            while self.pending:
                jid = self.pending.popleft()
                job = self.jobs.get(jid)
                if job and job["status"] == "queued":
                    job["status"] = "cancelled"
                    job["ok"] = False
                    job["error"] = "Queue cleared"
                    job["finished"] = _now()
                    evt = self.job_events.get(jid)
                    if evt:
                        evt.set()
                    count += 1
        return count

    # -- snapshots -----------------------------------------------------------

    def _load_snapshots(self):
        try:
            files = sorted(SNAPSHOT_DIR.glob("snap-*.json.gz"), key=lambda p: p.stat().st_mtime)
            loaded = []
            for path in files[-SNAPSHOT_RETENTION:]:
                try:
                    with gzip.open(path, "rt", encoding="utf-8") as stream:
                        snap = json.load(stream)
                    if isinstance(snap, dict) and isinstance(snap.get("scripts"), list):
                        loaded.append(snap)
                except (OSError, ValueError, json.JSONDecodeError):
                    continue
            self.snapshots.extend(loaded)
        except OSError:
            pass

    def _persist_snapshot(self, snap: dict):
        SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
        target = SNAPSHOT_DIR / f"{snap['id']}.json.gz"
        temp = target.with_suffix(".tmp")
        with gzip.open(temp, "wt", encoding="utf-8") as stream:
            json.dump(snap, stream, ensure_ascii=False, separators=(",", ":"))
        os.replace(temp, target)
        files = sorted(SNAPSHOT_DIR.glob("snap-*.json.gz"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in files[SNAPSHOT_RETENTION:]:
            try:
                old.unlink()
            except OSError:
                pass

    def handle_snapshots(self, payload: dict) -> dict:
        action = payload.get("action", "list")
        if self.read_only and action == "save":
            raise PermissionError("Blocked by Read-Only Inspector mode: snapshot saving is disabled.")
        with self.lock:
            if action == "save":
                snap = {
                    "id": "snap-" + uuid.uuid4().hex[:8],
                    "label": payload.get("label") or "snapshot",
                    "root": payload.get("root") or "game",
                    "created": _now(),
                    "scriptCount": len(payload.get("scripts") or []),
                    "scripts": payload.get("scripts") or [],
                }
                self.snapshots.append(snap)
                self._persist_snapshot(snap)
                return {k: v for k, v in snap.items() if k != "scripts"}
            if action == "list":
                items = [
                    {k: v for k, v in s.items() if k != "scripts"}
                    for s in reversed(self.snapshots)
                ]
                return {"snapshots": items, "count": len(items)}
            if action == "get":
                sid = payload.get("id")
                for s in self.snapshots:
                    if s["id"] == sid:
                        return dict(s)
                raise KeyError(f"Snapshot not found: {sid}")
        raise ValueError(f"Unknown snapshot action: {action}")

    # -- agent-chat event bridge ---------------------------------------------

    WEBHOOK_EVENTS = ("task_created", "task_claimed", "task_completed",
                      "tunnel_online", "webhook_test")

    # -- outbound webhooks (v8.0.0) -------------------------------------------
    # Operator systems (chat ops, CI, dashboards) subscribe to bridge events.
    # Deliveries run on one daemon thread with short retries; secrets are
    # stored only in the state file and never returned by the list route.
    def _webhooks_file(self):
        return self.state_dir / "webhooks.json"

    def _load_webhooks(self):
        try:
            data = json.loads(self._webhooks_file().read_text(encoding="utf-8"))
            return [h for h in data if isinstance(h, dict)] if isinstance(data, list) else []
        except (OSError, ValueError):
            return []

    def _save_webhooks(self):
        path = self._webhooks_file()
        tmp = path.with_suffix(".json.tmp")
        try:
            tmp.write_text(json.dumps(self._webhooks, indent=2), encoding="utf-8")
            tmp.replace(path)
        except OSError:
            pass

    def webhooks_list(self) -> list:
        with self._webhook_lock:
            return [{"id": h.get("id"), "url": h.get("url"),
                     "events": list(h.get("events") or []),
                     "enabled": bool(h.get("enabled", True)),
                     "createdAt": h.get("createdAt"),
                     "secretSet": bool(h.get("secret"))} for h in self._webhooks]

    def webhook_add(self, url, events, secret="") -> dict:
        import uuid as _uuid
        from urllib.parse import urlparse as _urlparse
        url = str(url or "").strip()
        parsed = _urlparse(url)
        loopback = (parsed.hostname or "") in ("127.0.0.1", "localhost", "::1")
        if parsed.scheme == "http":
            if not loopback:
                raise ValueError("Webhook URLs must use https (http is allowed only for loopback)")
        elif parsed.scheme != "https":
            raise ValueError("Webhook URL must start with https://")
        clean = [e for e in (events or []) if e in self.WEBHOOK_EVENTS]
        if not clean:
            raise ValueError(f"events must include at least one of: {', '.join(self.WEBHOOK_EVENTS)}")
        hook = {"id": _uuid.uuid4().hex[:12], "url": url, "events": clean,
                "secret": str(secret or ""), "enabled": True, "createdAt": time.time()}
        with self._webhook_lock:
            self._webhooks.append(hook)
            self._save_webhooks()
        return {"id": hook["id"], "url": url, "events": clean,
                "secretSet": bool(hook["secret"])}

    def webhook_remove(self, webhook_id) -> bool:
        with self._webhook_lock:
            before = len(self._webhooks)
            self._webhooks = [h for h in self._webhooks if h.get("id") != webhook_id]
            if len(self._webhooks) == before:
                return False
            self._save_webhooks()
            return True

    def fire_webhook(self, event, payload) -> int:
        with self._webhook_lock:
            targets = [dict(h) for h in self._webhooks
                       if h.get("enabled", True) and event in (h.get("events") or [])]
            for hook in targets:
                self._webhook_queue.append({"hook": hook, "event": event, "payload": payload})
        return len(targets)

    def fire_webhook_test(self, webhook_id="") -> int:
        with self._webhook_lock:
            targets = [dict(h) for h in self._webhooks
                       if not webhook_id or h.get("id") == webhook_id]
            for hook in targets:
                self._webhook_queue.append({"hook": hook, "event": "webhook_test",
                                            "payload": {"webhookId": hook.get("id")}})
        return len(targets)

    def maybe_fire_bus_webhook(self, body, result) -> int:
        if not isinstance(body, dict) or not isinstance(result, dict):
            return 0
        mapping = {"task_create": "task_created", "task_claim": "task_claimed",
                   "task_complete": "task_completed"}
        event = mapping.get(str(body.get("action") or "").strip().lower())
        if not event:
            return 0
        request = {k: body.get(k) for k in ("taskId", "id", "title", "agentId")
                   if body.get(k) is not None}
        return self.fire_webhook(event, {"request": request, "result": result})

    def _webhook_worker(self):
        while True:
            with self._webhook_lock:
                entry = self._webhook_queue.pop(0) if self._webhook_queue else None
            if entry is None:
                time.sleep(0.25)
                continue
            try:
                self._deliver_webhook(entry)
            except (OSError, ValueError, RuntimeError, KeyError, TypeError):
                continue  # a malformed hook or payload must not kill the worker

    def _deliver_webhook(self, entry) -> bool:
        import hmac as _hmac
        hook, event = entry["hook"], entry["event"]
        body = json.dumps({"event": event, "ts": time.time(),
                           "bridgeVersion": VERSION,
                           "data": entry["payload"]}).encode("utf-8")
        headers = {"Content-Type": "application/json", "X-Arena-Event": event}
        if hook.get("secret"):
            headers["X-Arena-Signature"] = "sha256=" + _hmac.new(
                str(hook["secret"]).encode("utf-8"), body, hashlib.sha256).hexdigest()
        for delay in (0, 2, 8):
            if delay:
                time.sleep(delay)
            try:
                req = urllib.request.Request(hook["url"], data=body, headers=headers, method="POST")
                with urllib.request.urlopen(req, timeout=10):
                    pass
            except (OSError, ValueError):
                continue
            self.telemetry.metrics.inc("bridge_webhook_deliveries_total", 1,
                                        {"event": event, "result": "ok"})
            return True
        self.telemetry.metrics.inc("bridge_webhook_deliveries_total", 1,
                                    {"event": event, "result": "failed"})
        return False

    def emit_agent_chat_event(self, payload: dict, result):
        """Forward persisted bus chat changes to the SSE/telemetry event stream.

        AgentBus keeps its own durable event ring. The browser, however, listens
        to the bridge's telemetry SSE stream, so successful chat actions need an
        explicit bridge event here; relying on the three-second snapshot poll
        made the UI look live while MCP/API posts were never actually pushed.
        """
        if not isinstance(payload, dict) or not isinstance(result, dict):
            return None
        action = str(payload.get("action") or "").strip().lower()
        kinds = {
            "post": "chat.message",
            "send": "chat.message",
            "channel_post": "chat.message",
            "chat_post": "chat.message",
            "dm_post": "chat.message",
            "chat_dm_send": "chat.message",
            "server_create": "chat.server_created",
            "server_delete": "chat.server_deleted",
            "server_join": "chat.server_joined",
            "server_leave": "chat.server_left",
            "channel_create": "chat.channel_created",
            "channel_delete": "chat.channel_deleted",
            "channel_pin": "chat.message_updated",
        }
        kind = kinds.get(action)
        if not kind:
            return None

        if action in ("channel_post", "chat_post"):
            data = {
                "id": result.get("id"),
                "serverId": result.get("serverId"),
                "channelId": result.get("channelId"),
                "sender": result.get("sender"),
                "role": result.get("role"),
                "preview": str(result.get("text") or "")[:200],
            }
        elif action in ("post", "send", "dm_post", "chat_dm_send"):
            data = {
                "id": result.get("id"),
                "dmId": result.get("to") or "board",
                "sender": result.get("sender") or result.get("from"),
                "role": result.get("role") or (result.get("meta") or {}).get("role"),
                "preview": str(result.get("body") or "")[:200],
            }
        elif action == "channel_pin":
            data = {"id": result.get("id"), "channelId": result.get("channelId"),
                    "pinned": bool(result.get("pinned"))}
        elif action in ("server_create", "server_join", "server_leave"):
            data = {"serverId": result.get("id"), "name": result.get("name"),
                    "agentId": payload.get("agentId") or payload.get("agent")}
            if action == "server_create":
                data["createdBy"] = result.get("createdBy")
        elif action == "server_delete":
            data = {"serverId": result.get("deleted") or payload.get("serverId"),
                    "actor": payload.get("actor") or payload.get("agentId") or "operator"}
        elif action == "channel_create":
            data = {"serverId": result.get("serverId"), "channelId": result.get("id"),
                    "name": result.get("name"), "kind": result.get("kind")}
        else:  # channel_delete
            data = {"channelId": result.get("deleted") or payload.get("channelId"),
                    "actor": payload.get("actor") or payload.get("agentId") or "operator"}
        return self.telemetry.events.emit(kind, data)

    # -- direct in-process dispatch for MCP engine ---------------------------

    def direct_dispatch(self, op: str, body: dict):
        if op == "health":
            with self.lock:
                online, st = self.legacy_studio_summary_unlocked()
                peers = self._active_peers_unlocked()
                tunnel_state = self.tunnel.state
                return {
                    "ok": True,
                    "version": VERSION,
                    "read_only": self.read_only,
                    "mcp_tools": len(TOOL_SPECS),
                    "studio_connected": online,
                    "studio": st,
                    "peers": peers,
                    "queued": len(self.pending),
                    "jobs": len(self.jobs),
                    "uptimeSeconds": round(_now() - self.started, 1),
                    "authMode": "scoped" if self.token else "open",
                    "confirmGate": self.confirm_gate_summary(),
                    "tunnel": {
                        "state": tunnel_state,
                        "publicUrl": self.tunnel.public_url,
                        "localUrl": self.tunnel.local_url,
                    },
                    "agents": self.bus.stats()["agents"],
                    "agentsOnline": self.bus.stats()["agentsOnline"],
                    "studios": {
                        "count": len(peers),
                        "online": sum(1 for p in peers if p["online"]),
                        "active": self.studio_pin,
                        "routing": "pinned" if self.studio_pin else "auto",
                    },
                    "queuePaused": self.queue_paused,
                    "queuePausedReason": self.queue_paused_reason,
                    "pluginAuth": self.plugin_auth_summary(),
                    "sweeper": {
                        "intervalSeconds": self.sweep_interval,
                        "offlineSeconds": self.sweep_offline_seconds,
                        "lastSweep": self._last_sweep or None,
                        "sweeps": self._sweeps,
                    },
                }
        if op == "state":
            with self.lock:
                online, st = self.legacy_studio_summary_unlocked()
                peers = self._active_peers_unlocked()
                recent = [summary(self.jobs[i]) for i in list(self.history)[-30:]][::-1]
                return {
                    "version": VERSION,
                    "read_only": self.read_only,
                    "mcp_tools": len(TOOL_SPECS),
                    "studio_connected": online,
                    "studio": st,
                    "peers": peers,
                    "queued": len(self.pending),
                    "snapshots": len(self.snapshots),
                    "pluginAuth": self.plugin_auth_summary(),
                    "recent": recent,
                    "server_time": _now(),
                    "uptimeSeconds": round(_now() - self.started, 1),
                    "bus": self.bus.stats(),
                    "tunnel": {
                        "state": self.tunnel.state,
                        "publicUrl": self.tunnel.public_url,
                    },
                }
        if op == "policy":
            return self.policy_report()
        if op == "studios":
            return self.fleet_snapshot()
        if op == "peers":
            with self.lock:
                peers = self._active_peers_unlocked()
                return {
                    "peers": peers,
                    "onlineCount": sum(1 for p in peers if p["online"]),
                }
        if op == "snapshots":
            return self.handle_snapshots(body)
        if op == "get_job":
            with self.lock:
                jid = body.get("id")
                if jid not in self.jobs:
                    raise KeyError(f"Unknown job id: {jid}")
                return dict(self.jobs[jid])
        if op == "submit_job":
            job, evt = self.enqueue_job(
                kind=body["type"],
                payload=body.get("payload"),
                note=body.get("note"),
                dm=body.get("dm"),
                peer_id=body.get("peer_id"),
                place_id=body.get("place_id"),
                idempotency_key=body.get("idempotencyKey") or body.get("idempotency_key"),
                priority=body.get("priority", 5),
                max_retries=body.get("maxRetries", body.get("max_retries", 0)),
                timeout=body.get("timeout"),
                trace=body.get("trace") if isinstance(body.get("trace"), dict) else None,
                actor=body.get("actor") if isinstance(body.get("actor"), dict) else None,
                confirmation=body.get("confirmation") if isinstance(body.get("confirmation"), dict) else None,
                principal=body.get("principal"),
                gate_cleared=bool(body.get("gateCleared")),
            )
            wait = float(body.get("wait") or 0)
            if wait > 0:
                evt.wait(timeout=min(wait, 120.0))
            with self.lock:
                return dict(self.jobs[job["id"]])
        if op == "confirmations":
            return self.confirmations_report(body)
        if op == "subscriptions":
            return self.mcp_dispatcher.subscription_status()
        if op == "mcp_event":
            return self.publish_mcp_event(body.get("kind"), body.get("detail"),
                                          body.get("level") or "info")
        if op == "bus":
            result = self.bus.handle(body)
            self.emit_agent_chat_event(body, result)
            self.maybe_fire_bus_webhook(body, result)
            return result
        if op == "workflow":
            return self.workflow_action(body)
        if op == "fleet":
            return self.fleet_action(body)
        if op == "broadcast":
            return self.broadcast(
                kind=body.get("type") or body.get("kind") or "ping",
                payload=body.get("payload"),
                timeout=float(body.get("timeout") or 20.0),
                dm=body.get("dm"),
                tool=body.get("tool"),
            )
        if op == "tunnel":
            return self.tunnel_action(body)
        if op == "tokens":
            return self.tokens.handle(body)
        if op == "metrics":
            return self.metrics_snapshot()
        if op == "audit":
            if body.get("verify"):
                return self.telemetry.audit.verify()
            return self.telemetry.audit.tail(int(body.get("limit") or 100), body.get("action"))
        if op == "events":
            if body.get("wait") is not None:
                return self.telemetry.events.tail(int(body.get("cursor") or 0), float(body.get("wait") or 0), int(body.get("limit") or 100))
            return self.telemetry.events.since(int(body.get("cursor") or 0), int(body.get("limit") or 200), body.get("kinds"))
        if op in ("ops", "ops_report"):
            return self.ops_report()
        if op == "queue_pause":
            return self.pause_queue(body.get("reason"))
        if op == "queue_resume":
            return self.resume_queue()
        if op == "sweep":
            return self.auto_sweep()
        if op == "queue_clear":
            cancelled = self.clear_queue()
            self.telemetry.audit.append("queue.clear", actor="internal", detail={"cancelled": cancelled})
            return {"cancelled": cancelled}
        if op == "reap":
            return self.reap_jobs()
        if op == "evict_playtest":
            return self.evict_playtest_peers(reason=(body or {}).get("reason") or "direct_evict")
        raise ValueError(f"Unknown internal op: {op}")

    # -- local console bootstrap tickets -------------------------------------

    BOOT_TICKET_TTL = 60.0

    MAX_BOOT_TICKETS = 8

    def issue_boot_ticket(self) -> str:
        """Mint a one-shot ticket for the local console. Invalidated on redeem.

        Outstanding tickets are capped: every reload mints one and an abandoned tab
        never redeems it, so without a cap a long-lived bridge would accumulate
        them. Oldest-first eviction keeps the live one working.
        """
        self.sweep_boot_tickets()
        ticket = secrets.token_urlsafe(24)
        now = _now()
        with self._boot_ticket_lock:
            while len(self._boot_tickets) >= self.MAX_BOOT_TICKETS:
                oldest = min(self._boot_tickets, key=lambda k: self._boot_tickets[k]["created"])
                self._boot_tickets.pop(oldest, None)
            self._boot_tickets[ticket] = {"exp": now + self.BOOT_TICKET_TTL, "created": now}
        return ticket

    def redeem_boot_ticket(self, ticket: str):
        """Consume a ticket. Returns the owner credential, or None."""
        if not ticket:
            return None
        now = _now()
        with self._boot_ticket_lock:
            row = self._boot_tickets.pop(ticket, None)
            for key, val in list(self._boot_tickets.items()):
                if val["exp"] <= now:
                    self._boot_tickets.pop(key, None)
        if not row or row["exp"] <= now:
            return None
        return self.token or None

    def sweep_boot_tickets(self):
        cutoff = _now()
        with self._boot_ticket_lock:
            for key in [k for k, v in self._boot_tickets.items() if v["exp"] <= cutoff]:
                self._boot_tickets.pop(key, None)

    def _tunnel_doctor(self, report: dict) -> dict:
        """Attach a plain-language exposure checklist to a tunnel report.

        `TunnelManager.status()` says what the supervisor process is doing;
        this adds what an operator actually needs before handing the public
        URL to a remote agent: is a credential in force, is the binary and
        named-token shape sane, did public `/api/health` verify this exact
        bridge, and is a human gate between the tunnel and write tools.
        Secret-free by construction: booleans and counts only, never a token.
        """
        checks = []

        def check(cid, label, status, detail):
            checks.append({"id": cid, "label": label, "status": status, "detail": detail})

        health = report.get("health") or {}
        public_url = report.get("publicUrl")
        if self.token:
            check("credential", "Bridge credential", "pass",
                  "A bridge token is configured, so the tunnel can publish and /mcp stays authenticated.")
        else:
            check("credential", "Bridge credential", "fail",
                  "No bridge token is configured. Run `python setup.py --tunnel` or start server.py with --token.")
        if report.get("managed"):
            if report.get("binaryAvailable"):
                check("binary", "Tunnel binary", "pass",
                      f"{report.get('flavor') or 'Tunnel'} binary found on PATH.")
            elif report.get("requested"):
                check("binary", "Tunnel binary", "fail",
                      "No cloudflared or ngrok binary found on PATH.")
            else:
                check("binary", "Tunnel binary", "warn",
                      "No tunnel requested yet. Start one from Operations or with --tunnel.")
        else:
            check("binary", "Tunnel binary", "info",
                  "External tunnel URL configured with --public-url; the bridge reports it but does not supervise it.")
        if report.get("named"):
            if report.get("namedTokenValid"):
                check("namedToken", "Named tunnel token", "pass",
                      "Cloudflare named-tunnel token shape is valid.")
            else:
                check("namedToken", "Named tunnel token", "fail",
                      "Cloudflare named-tunnel token is missing or malformed; copy the token value from Zero Trust.")
        if public_url:
            if health.get("ok"):
                check("publicHealth", "Public health", "pass",
                      "Public /api/health returns ok for this exact bridge version.")
            elif health.get("ok") is False:
                check("publicHealth", "Public health", "fail",
                      "Public /api/health is failing: " + str(health.get("detail") or "unknown error"))
            else:
                check("publicHealth", "Public health", "warn",
                      "Public URL is set but its health has not been verified yet.")
        elif report.get("urlVerificationPending"):
            check("publicHealth", "Public health", "warn",
                  "A tunnel URL was detected but stays withheld until public /api/health verifies this exact bridge version.")
        elif report.get("state") in ("online", "degraded") and report.get("named"):
            check("publicHealth", "Public health", "warn",
                  report.get("namedUrlHint") or "Named tunnel is connected; no public hostname is known to the bridge.")
        elif report.get("state") in ("starting", "reconnecting"):
            check("publicHealth", "Public health", "warn",
                  "Tunnel is still starting; no verified public URL yet.")
        else:
            check("publicHealth", "Public health", "info", "No verified public URL yet.")
        if report.get("named"):
            check("urlStability", "URL stability", "pass",
                  "Named tunnel keeps a stable hostname across restarts; remote MCP configs stay valid.")
        elif report.get("managed"):
            if public_url:
                check("urlStability", "URL stability", "warn",
                      "Quick-tunnel URL rotates whenever the tunnel restarts. Update remote MCP configs "
                      "after each restart, or configure a named tunnel for a stable endpoint.")
            else:
                check("urlStability", "URL stability", "info",
                      "Quick-tunnel URLs rotate on restart once published.")
        else:
            check("urlStability", "URL stability", "info",
                  "External tunnel URL; its stability is managed outside the bridge.")
        # What the endpoint can carry, not just whether it answers. A Cloudflare
        # Quick Tunnel is documented to have no SSE and a 200 in-flight request
        # cap; this bridge serves MCP stream responses, /api/events and chat live
        # updates over SSE, so "public health passes" is not the whole story.
        limits = report.get("limits") if isinstance(report.get("limits"), dict) else {}
        provider = limits.get("provider")
        if report.get("quickTunnel") or provider == "cloudflare-quick":
            check("tunnelLimits", "Transport limits", "warn",
                  "Cloudflare Quick Tunnel: no Server-Sent Events, 200 in-flight requests, "
                  "no uptime guarantee and a new hostname on every run. MCP stream responses, "
                  "/api/events, chat live updates and long-lived streams stall on this URL. "
                  "Use a named tunnel (--tunnel-token with --tunnel-name) for anything a "
                  "remote agent depends on.")
        elif provider == "cloudflare-named":
            check("tunnelLimits", "Transport limits", "pass",
                  "Named Cloudflare Tunnel: SSE stream responses work, there is no Quick Tunnel "
                  "in-flight cap, and the hostname lives in Cloudflare instead of rotating with "
                  "the process.")
        elif provider == "ngrok":
            check("tunnelLimits", "Transport limits", "info",
                  "ngrok tunnel: SSE works. Your plan's limits apply, and an endpoint without a "
                  "reserved domain changes hostname on restart.")
        elif provider == "external":
            check("tunnelLimits", "Transport limits", "info",
                  "External tunnel: its transport limits (SSE, concurrency, uptime) are managed "
                  "outside the bridge.")
        else:
            check("tunnelLimits", "Transport limits", "info",
                  "No tunnel is running yet, so no transport limits apply. They appear here "
                  "once one starts.")
        if "*" in self.allowed_origins:
            check("cors", "CORS allowlist", "fail",
                  "BRIDGE_ALLOWED_ORIGINS contains '*', so any web origin can drive the bridge. Remove it.")
        else:
            check("cors", "CORS allowlist", "pass",
                  "CORS allowlist is explicit (bridge host, tunnel URL, or listed origins).")
        gate_mode = str(getattr(self, "confirm_mode", "off") or "off")
        if self.read_only:
            check("posture", "Exposure posture", "info",
                  "Read-Only Inspector mode is on, so the tunnel can only serve read tools.")
        elif gate_mode == "off":
            check("posture", "Exposure posture", "warn",
                  "Confirmation gate is off: a tunnel token holder can call write tools without a human answer. "
                  "Restart with --require-confirm=destructive before handing out a public URL.")
        else:
            check("posture", "Exposure posture", "pass",
                  f"Confirmation gate mode is {gate_mode}, so gated tools need a human answer.")
        bind_host = getattr(self, "bind_host", None)
        if bind_host and _bind_is_public(bind_host):
            check("bind", "Bind address", "warn",
                  f"Also bound on {bind_host}: the bridge is reachable on the LAN as well as through the tunnel. "
                  "Prefer 127.0.0.1 plus the tunnel.")
        failing = [c for c in checks if c["status"] == "fail"]
        warnings = [c for c in checks if c["status"] == "warn"]
        worst = (failing or warnings or [None])[0]
        report["doctor"] = {
            "publicReady": bool(public_url and health.get("ok") and not failing),
            "failing": len(failing),
            "warnings": len(warnings),
            "worstDetail": worst["detail"] if worst else None,
            "checks": checks,
        }
        return report

    def tunnel_report(self) -> dict:
        """`/api/tunnel` with the *reason* when nothing is publishing.

        The GET used to return `tunnel.status()` verbatim, so a supervisor that
        never started and one that was still booting were byte-identical
        (`state: "stopped"`, `binaryAvailable: false`, no error). `setup.py`'s
        watchdog polls this route, so that identity is exactly why the terminal
        printed nothing. Both routes read this one function now, so the panel, the
        CLI and the startup banner cannot disagree about why there is no URL.
        """
        report = self.tunnel.status()
        if report.get("publicUrl"):
            return self._tunnel_doctor(report)          # publishing
        if report.get("state") in ("online", "degraded"):
            # A *named* tunnel connects to the edge without telling us its
            # hostname (the route lives in Cloudflare), so there is no URL to
            # scrape and saying "no public URL yet" forever would be a lie.
            # The manager already knows the hint; surface it as the reason.
            if report.get("named") and not report.get("lastError"):
                if not report.get("lastErrorCode"):
                    report["lastErrorCode"] = "named_no_url"
                report.setdefault(
                    "lastError",
                    report.get("namedUrlHint") or "Named tunnel is connected; no public URL is known.",
                )
                report.setdefault("remedy", _tunnel_remedy("named_no_url"))
            return self._tunnel_doctor(report)
        if report.get("state") in ("starting", "reconnecting"):
            code = report.get("lastErrorCode")
            if code:
                report.setdefault("remedy", _tunnel_remedy(code))
            return self._tunnel_doctor(report)          # genuinely on its way there, with any known remedy
        if not self.token:
            reason = "blocked_no_token"
        elif not self.tunnel.requested:
            reason = "not_requested"
        else:
            reason = self.tunnel.start_block_reason() or "not_started"
        if not report.get("lastErrorCode"):
            report["lastErrorCode"] = reason
        report.setdefault("lastError", (
            "Refusing to expose the bridge publicly without a token. Run "
            "`python setup.py --tunnel` or pass --token."
            if reason == "blocked_no_token"
            else self.tunnel.start_block_message(reason)
        ))
        report.setdefault("remedy", _tunnel_remedy(reason))
        return self._tunnel_doctor(report)

    # -- tunnel control ------------------------------------------------------

    def tunnel_action(self, payload: dict) -> dict:
        """Refuse to publish an unauthenticated bridge, then delegate.

        Every answer carries a reason when nothing is publishing. `start` used to
        reply `stopped` with an empty `lastError` for several very different
        situations (no binary, no credential, nothing requested), so the caller had
        nothing to print — which is exactly how "the cloudflare link does not show
        up anymore" arrived with no error attached.
        """
        action = ((payload or {}).get("action") or "status").lower()
        if action in ("start", "restart") and not self.token:
            status = self.tunnel.status()
            status.update({
                "state": "blocked",
                "running": False,
                "lastError": (
                    "Refusing to expose the bridge publicly without a token. "
                    "Run `python setup.py` (it writes bridge.token) or start server.py with --token."
                ),
                "lastErrorCode": "blocked_no_token",
                "remedy": _tunnel_remedy("blocked_no_token"),
                "security": "blocked_no_token",
            })
            self.telemetry.events.emit("tunnel.blocked", {"reason": "no_token"}, level="warn")
            self.telemetry.audit.append("tunnel.blocked", actor="system", detail={"reason": "no_token"}, outcome="denied")
            return self._tunnel_doctor(status)
        self.tunnel.handle(payload)
        # One report for every caller: the same function the GET route serves, so a
        # start that did nothing cannot look different from a status poll.
        report = self.tunnel_report()
        if action in ("start", "restart") and report.get("publicUrl"):
            self.fire_webhook("tunnel_online", {
                "publicUrl": report["publicUrl"], "state": report.get("state"),
                "flavor": report.get("flavor")})
        return report

    # -- ops reporting -------------------------------------------------------

    def metrics_snapshot(self) -> dict:
        with self.lock:
            online, _ = self.legacy_studio_summary_unlocked()
            peers_online = sum(1 for p in self._active_peers_unlocked() if p["online"])
            queued = len(self.pending)
            running = sum(1 for j in self.jobs.values() if j.get("status") == "running")
            jobs_total = len(self.jobs)
            online_flag = online
        bus_stats = self.bus.stats()
        t = self.telemetry.metrics
        t.gauge("bridge_peers_online", peers_online)
        t.gauge("bridge_studio_connected", 1 if online_flag else 0)
        t.gauge("bridge_queue_depth", queued)
        t.gauge("bridge_jobs_running", running)
        t.gauge("bridge_jobs_tracked", jobs_total)
        t.gauge("bridge_agents_online", bus_stats["agentsOnline"])
        t.gauge("bridge_tasks_open", sum(
            v for k, v in bus_stats["taskCounts"].items() if k in ("todo", "in_progress", "blocked")
        ))
        t.gauge("bridge_uptime_seconds", round(_now() - self.started, 1))
        t.gauge("bridge_tunnel_online", 1 if self.tunnel.state == "online" else 0)
        t.gauge("bridge_queue_paused", 1 if self.queue_paused else 0)
        t.gauge("bridge_sweeps_total", self._sweeps)
        return t.snapshot(uptime=_now() - self.started)

    def policy_report(self) -> dict:
        """The *effective* security posture, computed once and read by every surface.

        P5-M2: `mcp://bridge/policy`, `GET /api/policy` and the dashboard's policy panel all
        call this, so they cannot disagree about whether the bridge is exposed. It reports
        what is in force rather than what was asked for: the resolved auth mode, the gate
        mode, which tools the gate actually covers, the token population by role, the bound
        address, the tunnel, the body cap and the CORS allowlist.

        It also computes `risks`. A posture report that makes the reader derive "am I
        exposed?" from eight separate fields is a report nobody reads, and P0-S5's whole
        point was that an open bridge on a public bind was only visible in a startup log
        line.

        Nothing secret leaves this function, and that is a property of the shape rather than
        of the values: `auth.tokens` is **counts only** (total, active, revoked, expired, by
        role). There are no per-token rows here at all — no id, no label, and specifically no
        `prefix`, because `TokenRecord.view()`'s `prefix` is `raw[:8]`, the first eight
        characters of the real secret, and `GET /api/policy` is a *read*-scope route. Per-token
        rows live on admin-only `/api/tokens`. Do not "restore" them here: an earlier draft of
        this docstring claimed they were present, which is exactly the invitation that leaks
        eight characters of every credential to any read-scoped caller.
        """
        auth_mode = "scoped" if self.token else "open"
        gate = self.confirm_gate_summary()
        tokens = self.tokens.list()
        by_role = {}
        revoked = expired = 0
        now = _now()
        for row in tokens["tokens"]:
            role = row.get("role") or "unknown"
            by_role[role] = by_role.get(role, 0) + 1
            if row.get("revoked"):
                revoked += 1
            elif row.get("expires") and row["expires"] <= now:
                expired += 1

        gated_names = set(CONFIRM_GATED_TOOLS)
        tool_names = {spec["name"] for spec in TOOL_SPECS}
        destructive = sorted(spec["name"] for spec in TOOL_SPECS
                             if spec["annotations"].get("destructiveHint"))
        gated_tools = sorted(gated_names & tool_names)
        # `run_luau` is a job kind, not a tool: the gate covers both, and reporting it as a
        # tool would be a claim about a surface that does not exist.
        gated_job_kinds = sorted(gated_names - tool_names)
        ungated_destructive = sorted(set(destructive) - gated_names)

        bind_public = _bind_is_public(self.bind_host or "127.0.0.1")
        tunnel_state = self.tunnel.state
        public_url = self.tunnel.public_url
        allowlist = sorted(self.allowed_origins)

        risks = []

        def risk(rid, severity, message, fix):
            risks.append({"id": rid, "severity": severity, "message": message, "fix": fix})

        if auth_mode == "open":
            risk("auth_open", "critical",
                 "No credential is configured, so every route is open admin to anyone who "
                 "can reach this process.",
                 "Start without --no-auth so a bridge.token is generated (mode 0600), or "
                 "pass --token.")
        if bind_public:
            risk("public_bind", "critical" if auth_mode == "open" else "high",
                 f"Bound on {self.bind_host}, so anyone who can route to this machine can "
                 "reach the bridge.",
                 "Bind 127.0.0.1 and expose it with --tunnel (authenticated, TLS, "
                 "revocable) instead of an interface.")
        if public_url and auth_mode == "open":
            risk("tunnel_open", "critical",
                 f"A tunnel is publishing this bridge at {public_url} while authentication "
                 "is off.",
                 "Stop the tunnel, or configure a token before publishing it.")
        if gate.get("mode") == "off":
            risk("gate_off", "medium",
                 "The confirmation gate is off, so a prompt-injected agent can call any of "
                 f"the {len(gated_tools)} gated tools without a human deciding.",
                 "Restart with --require-confirm=destructive (the curated set), =write "
                 "(every non-read tool) or =all (lockdown); see docs/OPS.md 13.1.")
        # `--require-confirm` silently falls back to "off" for a value that is not one of
        # GATE_MODES, so an operator who typed `always` or `writes` believes a human is in
        # the loop and none is. `self.confirm_mode` is what was asked for;
        # `confirm_gate.mode` is what is in force. The gap is the finding.
        requested_mode = str(self.confirm_mode or "off").strip().lower()
        if requested_mode not in GATE_MODES:
            risk("gate_mode_unrecognised", "critical",
                 f"--require-confirm={requested_mode!r} is not one of "
                 f"{', '.join(GATE_MODES)}, so the gate fell back to "
                 f"{gate.get('mode')!r} — it is not protecting anything.",
                 "Use one of: --require-confirm=off | destructive | write | all.")
        if self.trust_proxy_host:
            risk("trust_proxy_host", "info",
                 "BRIDGE_TRUST_PROXY_HOST is on: a browser Origin that differs from this "
                 "Host is accepted when the request also carries a valid token. Useful "
                 "behind a preview proxy that rewrites Host; the token requirement is what "
                 "keeps it from being a cross-origin hole.",
                 "Turn it off (and list the real page origin in BRIDGE_ALLOWED_ORIGINS) if "
                 "you do not sit behind such a proxy.")
        if self.frame_wildcards:
            risk("framable_wildcard", "medium",
                 "BRIDGE_FRAME_PATTERNS is set, so the console may be framed by preview hosts "
                 f"matching {', '.join(self.frame_wildcards)}. Any other site is still refused "
                 "by the browser.",
                 "Set BRIDGE_FRAME_ANCESTORS to one exact preview origin instead, or unset "
                 "BRIDGE_FRAME_PATTERNS.")
        if self.frame_ancestors:
            risk("framable_previews", "info",
                 "BRIDGE_FRAME_ANCESTORS is set, so the console documents may be framed by "
                 f"{', '.join(self.frame_ancestors)}. That is what makes an embedded preview "
                 "visible; any other site is still refused by the browser.",
                 "Clear BRIDGE_FRAME_ANCESTORS to return to `frame-ancestors 'none'` / "
                 "X-Frame-Options: DENY.")
        if "*" in self.allowed_origins:
            risk("cors_wildcard", "high",
                 "The CORS allowlist contains '*', so any origin may drive the bridge from "
                 "a browser.",
                 "Remove '*' from BRIDGE_ALLOWED_ORIGINS; an empty allowlist already "
                 "permits the bridge's own Host and the active tunnel URL.")
        if ungated_destructive:
            risk("destructive_not_gated", "review",
                 "These tools are annotated destructiveHint but are not confirm-gated: "
                 + ", ".join(ungated_destructive) + ".",
                 "Either add them to CONFIRM_GATED_TOOLS or correct the annotation; this "
                 "report computes the difference so the two cannot drift silently.")
        if self.read_only:
            risk("read_only", "info",
                 "Read-only Inspector mode is on: mutating jobs and tools are refused.",
                 "None needed; this is the safe posture.")

        order = {"critical": 0, "high": 1, "medium": 2, "review": 3, "info": 4}
        risks.sort(key=lambda r: (order.get(r["severity"], 9), r["id"]))
        # `riskLevel` answers "must the operator act now?", so only actionable severities
        # set it. A `review` or `info` item still appears in `risks` — a headline level that
        # can never read "ok" trains everyone to ignore it.
        actionable = [r for r in risks if r["severity"] in ("critical", "high", "medium")]
        worst = actionable[0]["severity"] if actionable else "ok"

        return {
            "version": VERSION,
            "generatedAt": now,
            "mcpTools": self.mcp_dispatcher.tool_list_estimate(),
            "riskLevel": worst,
            "actionableRisks": len(actionable),
            "exposed": bool(auth_mode == "open" or bind_public or (public_url and auth_mode == "open")),
            "risks": risks,
            "auth": {
                "mode": auth_mode,
                "readOnly": self.read_only,
                "credentialConfigured": bool(self.token),
                "tokens": {
                    "count": tokens["count"],
                    "active": tokens["active"],
                    "revoked": revoked,
                    "expired": expired,
                    "byRole": dict(sorted(by_role.items())),
                    "roles": tokens["roles"],
                },
            },
            "confirmGate": {
                **gate,
                "enabled": gate.get("mode") != "off",
                "gatedToolCount": len(gated_tools),
                "gatedTools": gated_tools,
                "gatedJobKinds": gated_job_kinds,
                "destructiveToolCount": len(destructive),
                "destructiveTools": destructive,
                "destructiveNotGated": ungated_destructive,
            },
            "network": {
                "bind": {
                    "host": self.bind_host,
                    "port": self.bind_port,
                    "public": bind_public,
                    "loopback": (self.bind_host or "127.0.0.1") in ("127.0.0.1", "localhost", "::1"),
                },
                "maxBodyBytes": self.max_body_bytes,
                "cors": {
                    "allowlist": allowlist,
                    "wildcard": "*" in self.allowed_origins,
                    # What an empty allowlist actually means, because "no origins allowed"
                    # would be the wrong reading of the safe default.
                    "policy": ("explicit allowlist" if allowlist else
                               "same-origin only: the bridge's own Host header and the "
                               "active tunnel URL"),
                    # v7.0.1: an unknown Origin is forgiven only for a caller that
                    # already proved it holds a credential, and only when the
                    # operator opted in. Reported here so the posture panel cannot
                    # silently disagree with the guard.
                    "trustProxyHost": bool(self.trust_proxy_host),
                    "proxyHostRequiresToken": True,
                    # Where the console may be embedded. Empty means the strict
                    # default: not framable at all.
                    "frameAncestors": list(self.frame_ancestors) + list(self.frame_wildcards),
                    # Exactly what `_cors_origin` does: a browser request whose Origin is
                    # allowed gets that Origin echoed back, one that is not gets "null", and
                    # a request with no Origin header (curl, Studio's HttpService, the CLI)
                    # gets "*" - which is inert, since no browser is reading the response.
                    "reflectsAllowedRequestOrigin": True,
                    "wildcardWhenNoOriginHeader": True,
                },
            },
            "tunnel": {
                "state": tunnel_state,
                "publicUrl": public_url,
                "localUrl": self.tunnel.local_url,
                "flavor": self.tunnel.flavor,
            },
            "web": webtools.policy_report(),
            "surface": {
                "mcpTools": len(TOOL_SPECS),
                "mcpResources": len(RESOURCES),
                "mcpResourceTemplates": len(RESOURCE_TEMPLATES),
                "mcpPrompts": len(PROMPTS),
            },
        }

    def workflow_snapshot(self, **kwargs) -> dict:
        """The canvas model: agents, tasks, edges, lanes and KPIs, read-only."""
        return workflow_core.build_board(self.bus, **kwargs)

    def workflow_action(self, body: dict) -> dict:
        """Push/pull/review over the workflow board. Every write goes through the bus."""
        return workflow_core.handle(self.bus, body)

    def ops_report(self) -> dict:
        health = self.direct_dispatch("health", {})
        metrics = self.metrics_snapshot()
        bus_stats = self.bus.stats()
        tasks = self.bus.list_tasks(include_done=False)
        audit = self.telemetry.audit.tail(10)
        with self.lock:
            recent = [summary(self.jobs[i]) for i in list(self.history)[-12:]][::-1]
        gate_status = self.confirm_gate.status()
        confirm_block = {
            "mode": gate_status["mode"],
            "enabled": gate_status["mode"] != "off",
            "ttlSeconds": gate_status["ttlSeconds"],
            "allowanceSeconds": gate_status["allowanceSeconds"],
            "pending": gate_status["pending"],
            "pendingCount": gate_status["pendingCount"],
            "allowances": gate_status["allowances"],
            "counters": gate_status["counters"],
            "recentDecisions": gate_status["recentDecisions"][:10],
        }
        try:
            subscriptions_block = self.mcp_dispatcher.subscription_status()
        except Exception:  # noqa: BLE001
            subscriptions_block = {"count": 0, "subscriptions": []}
        self.telemetry.metrics.gauge("bridge_confirmations_pending", gate_status["pendingCount"])
        self.telemetry.metrics.gauge("bridge_mcp_subscriptions", subscriptions_block.get("count", 0))
        return {
            "ok": True,
            "version": VERSION,
            "uptimeSeconds": round(_now() - self.started, 1),
            "health": health,
            "tunnel": self.tunnel_report(),
            "webhooks": {"count": len(self._webhooks), "events": list(self.WEBHOOK_EVENTS)},
            "mcpTools": self.mcp_dispatcher.tool_list_estimate(),
            "metrics": {
                "counters": {f"{c['name']}{json.dumps(c['labels'], sort_keys=True) if c['labels'] else ''}": c["value"] for c in metrics["counters"][:80]},
                "histograms": metrics["histograms"][:20],
            },
            "bus": bus_stats,
            "openTasks": tasks["tasks"][:20],
            "audit": audit["entries"],
            "recentJobs": recent,
            "queue": {
                "paused": self.queue_paused,
                "reason": self.queue_paused_reason,
                "pausedAt": self.queue_paused_at,
                "depth": health.get("queued"),
            },
            "sweeper": {
                "intervalSeconds": self.sweep_interval,
                "offlineSeconds": self.sweep_offline_seconds,
                "lastSweep": self._last_sweep or None,
                "sweeps": self._sweeps,
                "tasksReaped": bus_stats.get("tasksReaped"),
                "agentsReaped": bus_stats.get("agentsReaped"),
            },
            "jobLatency": self._job_latency_summary(),
            "fleet": self.fleet_snapshot(),
            "mcp": {
                "protocolVersions": list(SUPPORTED_PROTOCOL_VERSIONS),
                "modernProtocol": MODERN_PROTOCOL_VERSION,
                "tasks": len(getattr(self.mcp_dispatcher, "tasks", {}) or {}),
                "confirmGate": confirm_block,
                "subscriptions": subscriptions_block,
                "autoTaskMs": getattr(self.mcp_dispatcher, "auto_task_ms", 0.0),
                "legacyConfirmWaitSeconds": getattr(self.mcp_dispatcher, "legacy_wait_seconds", 0.0),
            },
            "servedAt": _now(),
        }

    def _job_latency_summary(self, limit: int = 300) -> dict:
        """p50/p95 wall time per tool over recent completed jobs (no external deps)."""
        with self.lock:
            samples = {}
            for job_id in list(self.history)[-limit:]:
                job = self.jobs.get(job_id) or {}
                duration = job.get("duration_ms")
                if not isinstance(duration, (int, float)) or duration <= 0:
                    continue
                samples.setdefault(job.get("type") or "unknown", []).append(float(duration))
        out = {}
        for tool, values in samples.items():
            values.sort()
            count = len(values)
            if not count:
                continue
            out[tool] = {
                "count": count,
                "p50": round(values[min(count - 1, int(0.50 * count))], 1),
                "p95": round(values[min(count - 1, int(0.95 * count))], 1),
                "max": round(values[-1], 1),
                "mean": round(sum(values) / count, 1),
            }
        return dict(sorted(out.items(), key=lambda kv: -kv[1]["count"])[:20])


def summary(job: dict) -> dict:
    out = job.get("result")
    if isinstance(out, str) and len(out) > 400:
        out = out[:400] + " ..."
    return {
        "id": job["id"],
        "type": job["type"],
        "dm": job.get("dm") or job.get("target_dm"),
        "status": job["status"],
        "note": job["note"],
        "ok": job["ok"],
        "error": job["error"],
        "result": out,
        "trace": job.get("trace"),
        "actor": job.get("actor"),
        "duration_ms": job.get("duration_ms"),
        "created": job["created"],
        "finished": job["finished"],
    }


# ----------------------------------------------------------------------------
# HTTP Handler Factory
# ----------------------------------------------------------------------------

def make_http_handler(state: BridgeState):
    class Handler(BaseHTTPRequestHandler):
        server_version = f"ArenaRobloxMCPBridge/{VERSION}"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            if os.environ.get("BRIDGE_VERBOSE"):
                super().log_message(fmt, *args)

        def _is_loopback(self) -> bool:
            ip = (self.client_address[0] or "").strip()
            forwarded = self.headers.get("CF-Connecting-IP") or self.headers.get("X-Forwarded-For")
            if forwarded:
                return False
            return ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

        def _proxy_host_trusted(self, qs: dict = None, required: str = "read") -> bool:
            """May an unknown Origin be forgiven because a proxy rewrote Host?

            Only with `BRIDGE_TRUST_PROXY_HOST`, and only for a caller that has
            *already* proved it holds a credential with enough role for this
            request. Rate limits are not consumed (the real `_auth_ctx` does that
            once), and nothing is forgiven for an anonymous request. Without this,
            "trust the proxy host" would be a cross-origin hole: any page holding
            a token could drive the bridge from anywhere.
            """
            if not state.trust_proxy_host:
                return False
            # Scope it: only the operator console is reachable this way. `/mcp` and
            # the ops APIs keep the strict origin rule, so a proxied preview page
            # with a token cannot become a remote control for Studio.
            path = urlparse(self.path).path
            if not (path == "/" or path.startswith("/static/") or path.startswith("/api/")):
                return False
            if path == "/mcp" or path.startswith("/mcp/"):
                return False
            if not (state.token or state.tokens.records):
                return False
            supplied = self._supplied_token(qs or {}, allow_query=False)
            if not supplied:
                return False
            record, rate = state.tokens.authenticate(supplied, consume_rate=False)
            if record is None or (rate and not rate.get("allowed")):
                return False
            return TokenStore.role_allows(record.role, required)

        def _console_is_local(self) -> bool:
            """Is this request the operator's own browser, on this machine?

            Stricter than `_is_local_convenience_request`: a ticket only exists to
            move the credential from `bridge.token` into the operator's browser, so
            it must not be handed to a cross-site subresource, a proxied request, or
            a navigation for any other Host. Returns a Host check as well, because
            `_is_loopback()` alone does not look at the Host a proxy rewrote.
            """
            if not self._is_loopback():
                return False
            # `same-site` is legitimate here and easy to miss: a browser that has
            # both `localhost` and `127.0.0.1` mapped does not treat them as the
            # same *origin*, so navigating between them labels the request
            # `same-site`. It still names this host in `Host:`, which is what the
            # check below has to validate anyway. `cross-site` stays refused.
            if self.headers.get("Sec-Fetch-Site", "").lower() not in (
                    "", "none", "same-origin", "same-site"):
                return False
            # A redirect from HTTP/2 push, a prefetch, a nested frame: all of them
            # are not "the operator opened this page". Only a document navigation
            # (or a client that sends nothing at all) may collect a credential.
            if self.headers.get("Sec-Fetch-Dest", "").lower() not in ("", "document"):
                return False
            if self.headers.get("Sec-Fetch-Mode", "").lower() not in ("", "navigate"):
                return False
            try:
                host = urlsplit("http://" + (self.headers.get("Host") or ""))
            except ValueError:
                return False
            return (host.hostname in ("localhost", "127.0.0.1", "::1")
                    and (host.port or 80) == self.server.server_port
                    and not host.username and not host.password
                    and not host.path and not host.query and not host.fragment)

        def _handle_local_bootstrap(self):
            """`POST /api/local-bootstrap` — mint a ticket; `POST` with one — redeem it.

            The mint is the only step that needs to be local; the redeem is proved by
            possession of a value that was just minted for this machine, so a page on
            another origin cannot race for it (it has no way to read the response).
            """
            try:
                payload = self._body()
            except BodyLimitError as exc:
                return self._send(exc.status_code, {"error": exc.message})
            except (ValueError, UnicodeDecodeError):
                return self._send(400, {"error": "invalid JSON body"})
            if not isinstance(payload, dict):
                return self._send(400, {"error": "expected a JSON object"})
            if payload.get("ticket"):
                # Locality is required on both halves: a ticket is unguessable and
                # single-use, but there is no reason for a tunnel/LAN request to
                # redeem one, so the narrower rule is the one to state.
                if not self._console_is_local():
                    return self._send(403, {
                        "error": "the console bootstrap is only available from 127.0.0.1",
                    })
                token = state.redeem_boot_ticket(str(payload["ticket"]))
                if not token:
                    return self._send(401, {"error": "unknown or expired bootstrap ticket"})
                return self._send(200, {"token": token, "tokenRequired": True})
            if not state.token:
                return self._send(200, {"tokenRequired": False, "authDisabled": True})
            if not self._console_is_local():
                return self._send(403, {
                    "error": "the console bootstrap is only available from 127.0.0.1; "
                             "open the console on the machine running the bridge, or paste "
                             "the token from bridge.token",
                })
            ticket = state.issue_boot_ticket()
            return self._send(200, {
                "ticket": ticket,
                "expiresIn": int(BridgeState.BOOT_TICKET_TTL),
                "tokenRequired": True,
            })

        def _is_local_convenience_request(self) -> bool:
            """Only the local dashboard/CLI gets token bootstrap or anonymous reads.

            Socket loopback alone is insufficient: hostile web pages can request
            localhost, and reverse proxies may connect from loopback as well.

            v7.0.1: the Origin's scheme is not what makes a request local — a TLS
            terminator in front of a plain-HTTP bridge sends `https://` for a page
            that is genuinely same-host, and comparing it against a `http://`
            reconstruction rejected every legitimate write. Host and port decide;
            the scheme only has to be http or https.
            """
            if not self._is_loopback():
                return False
            if self.headers.get("Sec-Fetch-Site", "").lower() not in ("", "none", "same-origin"):
                return False
            try:
                host = urlsplit("http://" + (self.headers.get("Host") or ""))
                if (host.hostname not in ("localhost", "127.0.0.1", "::1") or
                        (host.port or 80) != self.server.server_port or
                        host.username is not None or host.password is not None or
                        host.path or host.query or host.fragment):
                    return False
                origin = self.headers.get("Origin")
                if origin:
                    parsed = urlsplit(origin)
                    if (parsed.hostname != host.hostname or
                            (parsed.port or 80) != (host.port or 80) or
                            parsed.username is not None or parsed.password is not None or
                            parsed.path or parsed.query or parsed.fragment or
                            parsed.scheme not in ("http", "https")):
                        return False
            except ValueError:
                return False
            return True

        def _request_origin(self) -> str:
            host_hdr = (self.headers.get("Host") or f"127.0.0.1:{self.server.server_port}").strip()
            forwarded_proto = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
            proto = "https" if (self.headers.get("CF-Connecting-IP") or forwarded_proto == "https") else "http"
            return f"{proto}://{host_hdr}".rstrip("/")

        def _is_allowed_origin(self, qs: dict = None, required: str = "read") -> bool:
            """DNS-rebinding and cross-origin browser request guard (MCP security spec).

            Non-browser clients (CLI, curl, Python SDKs, Roblox Studio HttpService)
            do not send `Origin` and pass through. When `Origin` IS present, it must
            match the server's own Host, the active public tunnel URL, or an
            explicit `BRIDGE_ALLOWED_ORIGINS` entry.
            """
            raw_origin = self.headers.get("Origin")
            if raw_origin is None:
                return True
            origin = raw_origin.strip().rstrip("/")
            if not origin or origin.lower() == "null":
                return "*" in state.allowed_origins
            if "*" in state.allowed_origins or origin in state.allowed_origins:
                return True
            try:
                parsed = urlsplit(origin)
            except ValueError:
                return False
            if parsed.scheme not in ("http", "https") or not parsed.hostname:
                return False
            if parsed.username is not None or parsed.password is not None or parsed.path or parsed.query or parsed.fragment:
                return False

            # Match against the active or configured tunnel public URL.
            for candidate in (state.tunnel.public_url, state.tunnel.user_public_url):
                if candidate and origin.lower() == candidate.rstrip("/").lower():
                    return True

            # Match against the incoming Host header (normalizing default ports 80/443).
            try:
                host = urlsplit(self._request_origin())
            except ValueError:
                return False
            origin_port = parsed.port or (443 if parsed.scheme == "https" else 80)
            host_port = host.port or (443 if host.scheme == "https" else 80)
            same_host = parsed.hostname.lower() == (host.hostname or "").lower()
            if same_host and origin_port == host_port:
                return True
            # v7.0.1: the same host seen through a TLS terminator. A tunnel
            # (cloudflared/ngrok) or a codespaces-style preview proxy presents the
            # browser with `https://host` while forwarding to
            # `http://127.0.0.1:port`, and it does not always pass
            # `X-Forwarded-Proto`, so `_request_origin()` says `http` and the port
            # comparison above fails. The operator then gets 403 "Origin not
            # allowed" on every POST with a perfectly valid token — the reported
            # "I pasted the token and it still would not let me in" bug.
            #
            # This is not a DNS-rebinding bypass: rebinding needs an
            # attacker-controlled *hostname* that resolves here, and `same_host`
            # means the Origin names the very Host the request arrived on. Only
            # the scheme (and with it the default port) may differ.
            if same_host and parsed.port is None:
                return True
            # A preview/dev proxy that rewrites Host (E2B, codespaces, ngrok http)
            # makes Origin and Host disagree for a *legitimate* page. Trusting it
            # unconditionally would be a cross-origin hole, so this branch only
            # applies when the request already carried a credential with the role
            # this route needs. `_auth_ctx` runs after this check, so ask the
            # token store directly here; an anonymous request changes nothing.
            if self._proxy_host_trusted(qs, required=required):
                return True
            loopbacks = {"localhost", "127.0.0.1", "::1"}
            if (
                parsed.hostname.lower() in loopbacks
                and (host.hostname or "").lower() in loopbacks
                and origin_port == self.server.server_port
            ):
                return True
            return False

        def _check_origin(self, qs: dict = None, required: str = "read") -> bool:
            if self._is_allowed_origin(qs, required=required):
                return True
            state.telemetry.metrics.inc("bridge_origin_rejections_total", 1)
            self._send(403, {"error": "Origin not allowed", "origin": self.headers.get("Origin")})
            return False

        def _oauth_protected_resource_metadata(self, path_scoped: bool = True) -> dict:
            """RFC 9728 OAuth 2.0 Protected Resource Metadata for MCP clients."""
            origin = self._request_origin()
            meta = {
                "resource": f"{origin}/mcp" if path_scoped else origin,
                "bearer_methods_supported": ["header"],
                "scopes_supported": ["mcp:read", "mcp:write", "mcp:admin"],
                "resource_name": "Arena Roblox Studio MCP Bridge",
                "resource_documentation": f"{origin}/api/agent-guide",
            }
            issuer = (os.environ.get("BRIDGE_OAUTH_ISSUER") or "").strip()
            if issuer:
                meta["authorization_servers"] = [issuer]
            return meta

        def _www_authenticate_header(self, code: int, required: str = "read") -> str:
            origin = self._request_origin()
            res_meta = f"{origin}/.well-known/oauth-protected-resource/mcp"
            scope = f"mcp:{required}"
            if code == 403:
                return (
                    f'Bearer realm="arena-roblox-studio-mcp", error="insufficient_scope", '
                    f'scope="{scope}", resource_metadata="{res_meta}"'
                )
            return f'Bearer realm="arena-roblox-studio-mcp", resource_metadata="{res_meta}", scope="{scope}"'

        def _mcp_headers(self, protocol_version: str = None) -> dict:
            """`Mcp-Session-Id` is a legacy-era artefact: the 2026-07-28 core
            removed protocol sessions, so modern answers do not advertise one."""
            if (protocol_version or "") == MODERN_PROTOCOL_VERSION:
                return {"MCP-Protocol-Version": MODERN_PROTOCOL_VERSION}
            return {"Mcp-Session-Id": state.session_id}

        def _cors_origin(self, public_discovery: bool = False) -> str:
            if public_discovery:
                return "*"
            req_origin = self.headers.get("Origin")
            if not req_origin:
                return "*"
            return req_origin.strip() if self._is_allowed_origin() else "null"

        def _send(
            self,
            code: int,
            body,
            ctype: str = "application/json; charset=utf-8",
            extra_headers: dict = None,
            public_discovery: bool = False,
        ):
            if isinstance(body, (dict, list)):
                body = json.dumps(body, separators=(",", ":"))
            data = body.encode("utf-8") if isinstance(body, str) else body
            # v8.0.0 perf: gzip large text/JSON responses (dashboard assets and
            # the ~200KB tools/list payload shrink ~75-85% over tunnels).
            # Clients that do not send Accept-Encoding: gzip see identical bytes.
            gzipped = False
            accept_encoding = self.headers.get("Accept-Encoding", "") or ""
            if (len(data) >= 4096 and "gzip" in accept_encoding
                    and (ctype.startswith("text/") or "json" in ctype or "javascript" in ctype)):
                data = gzip.compress(data, 6)
                gzipped = True
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            if gzipped:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Access-Control-Allow-Origin", self._cors_origin(public_discovery=public_discovery))
            self.send_header(
                "Access-Control-Allow-Headers",
                "Authorization, Content-Type, X-Arena-Token, MCP-Protocol-Version, "
                "Mcp-Session-Id, Mcp-Method, Mcp-Name, Last-Event-ID, Idempotency-Key",
            )
            self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
            self.send_header(
                "Access-Control-Expose-Headers",
                "Mcp-Session-Id, MCP-Protocol-Version, X-Arena-Subscription, X-Arena-Task, WWW-Authenticate",
            )
            # v6.1.0 (P0-S3): every document/script the bridge serves is framed
            # by a strict CSP with no `'unsafe-inline'` for script, plus
            # `X-Frame-Options: DENY` for browsers that predate `frame-ancestors`.
            if str(ctype).split(";")[0].strip().lower() in (
                "text/html", "application/javascript", "text/javascript", "text/css"
            ):
                is_html = str(ctype).split(";")[0].strip().lower() == "text/html"
                # v7.0.2: the dashboard embeds /chat in a same-origin iframe, the
                # same way every other tab owns its pane. `frame-ancestors 'none'`
                # made that frame blank — the console "not loading" with a working
                # server. Same-origin framing is not a clickjacking risk: a
                # cross-site page still cannot frame us.
                same_origin_frame = is_html and _is_document_path(urlparse(self.path).path)
                for hk, hv in security_headers_for(state, is_html,
                                                   same_origin_frame=same_origin_frame).items():
                    if hk == "X-Content-Type-Options":
                        continue
                    self.send_header(hk, hv)
            has_cache = extra_headers and any(k.lower() == "cache-control" for k in extra_headers)
            if not has_cache:
                self.send_header("Cache-Control", "public, max-age=300" if public_discovery else "no-store")
            if extra_headers:
                for hk, hv in extra_headers.items():
                    self.send_header(hk, hv)
            try:
                self.end_headers()
                if data:
                    self.wfile.write(data)
            except OSError:
                # Client went away mid-response (browser tab closed during
                # a minutes-long /api/self-test, tunnel dropped, ...). On
                # Windows that surfaces as ConnectionAbortedError
                # (WSAECONNABORTED 10053) — a *sibling* of ConnectionResetError
                # under ConnectionError, so the old
                # `except (BrokenPipeError, ConnectionResetError)` let it
                # escape and socketserver printed a full traceback per abort.
                # Any OSError on a client socket write means the same thing:
                # nobody is listening any more, and there is nothing to send.
                pass

        def handle_expect_100(self):
            """Answer `Expect: 100-continue` *after* checking the declared size.

            v6.1.0 (P1-B5): the base class answers `100 Continue` unconditionally,
            so an oversized body was uploaded in full and only then rejected —
            the 32 MB cap was enforced after the bytes had already arrived.
            """
            raw_len = self.headers.get("Content-Length")
            try:
                length = int(raw_len) if raw_len else 0
            except ValueError:
                self.send_error(400, f"Invalid Content-Length header: {raw_len!r}")
                return False
            if length < 0:
                self.send_error(400, "Negative Content-Length header")
                return False
            if length > state.max_body_bytes:
                self.send_error(
                    413,
                    f"Request body ({length} bytes) exceeds maximum allowed "
                    f"({state.max_body_bytes} bytes)",
                )
                return False
            self.log_request(code=100)
            self.send_response_only(HTTPStatus.CONTINUE)
            self.end_headers()
            return True

        def _read_body_raw(self) -> bytes:
            raw_len = self.headers.get("Content-Length")
            if not raw_len:
                # v6.1.0 (P1-B5): a chunked request has no Content-Length, and
                # returning b"" made every route see `{}` — a confusing 400 on
                # some routes and a *silent no-op* on others (`POST /api/jobs`
                # with no type, an approve with no requestId). Say what is wrong
                # instead of pretending the body was empty.
                if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
                    raise BodyLimitError(
                        411,
                        "chunked Transfer-Encoding is not supported; send Content-Length "
                        "(curl: use -d/--data-binary with a real file, not a pipe)",
                    )
                return b""
            try:
                length = int(raw_len)
            except ValueError as exc:
                raise BodyLimitError(400, f"Invalid Content-Length header: {raw_len!r}") from exc
            if length < 0:
                raise BodyLimitError(400, "Negative Content-Length header")
            if length > state.max_body_bytes:
                raise BodyLimitError(
                    413,
                    f"Request body ({length} bytes) exceeds maximum allowed ({state.max_body_bytes} bytes)",
                )
            if length == 0:
                return b""
            return self.rfile.read(length)

        def _body(self):
            raw = self._read_body_raw()
            if not raw:
                return {}
            try:
                return json.loads(raw.decode("utf-8"))
            except Exception:
                return {"_raw": raw.decode("utf-8", "replace")}

        @staticmethod
        def _int_qs(qs: dict, key: str, default: int = 0, minimum: int = 0, maximum: int = 10000) -> int:
            try:
                value = int((qs.get(key) or [default])[0])
            except (TypeError, ValueError):
                return default
            return max(minimum, min(value, maximum))

        def _supplied_token(self, qs: dict, allow_query: bool = False):
            # v6.1.0 (P0-S2): `?token=` is accepted on exactly one route — the
            # SSE stream, which cannot set headers — so a credential cannot ride
            # in a bookmarked/shared URL everywhere else. Use X-Arena-Token /
            # Authorization elsewhere.
            bearer = self.headers.get("Authorization", "")
            bearer_tok = bearer[7:].strip() if bearer.lower().startswith("bearer ") else None
            if allow_query:
                return (
                    qs.get("token", [None])[0]
                    or self.headers.get("X-Arena-Token")
                    or bearer_tok
                )
            return self.headers.get("X-Arena-Token") or bearer_tok

        def _ticket_ok(self, qs: dict) -> bool:
            ticket = (qs.get("ticket") or [None])[0]
            return bool(ticket) and state.consume_sse_ticket(str(ticket))

        def _route_scope(self, required: str) -> str:
            """Raise `required` to the floor declared in `auth_core` for this path.

            v6.1.0 (P0-S6): `READ_ONLY_PATHS`/`ADMIN_PATHS` used to be dead code —
            nothing read them, so `/api/plugin/download` sat in `READ_ONLY_PATHS`
            while the route handed out the owner token. They are now the written-down
            policy and a handler can require *more* than the floor, never less.
            """
            declared = path_scope(urlparse(self.path).path)
            if not declared:
                return required
            if ROLE_RANK.get(declared, 0) > ROLE_RANK.get(required, 0):
                return declared
            return required

        def _auth_ctx(self, qs: dict, required: str = "read", allow_loopback: bool = False,
                      allow_query_token: bool = False):
            """Return (context, error). Auth is a no-op when no token is configured."""
            required = self._route_scope(required)
            # The Studio plugin cannot set an Authorization header reliably across
            # `HttpService:RequestAsync` versions, so its three routes keep the
            # query token. Everything else (dashboard, CLI, MCP) is header-only.
            if not allow_query_token:
                allow_query_token = urlparse(self.path).path in PLUGIN_QUERY_TOKEN_PATHS
            if allow_query_token and self._ticket_ok(qs):
                return {"role": "read", "id": "sse-ticket", "label": "sse-ticket"}, None
            supplied = self._supplied_token(qs, allow_query=allow_query_token)
            ctx, err = state.authenticate(
                supplied,
                is_loopback=self._is_loopback(),
                required=required,
            )
            if err and allow_loopback and required == "read" and not supplied and self._is_local_convenience_request():
                # Backwards-compatible convenience for local dashboards/CLIs on
                # read-only discovery endpoints. Never applied to /mcp or writes.
                return {"role": "read", "id": "loopback", "label": "loopback"}, None
            return ctx, err

        def _authorized(self, qs: dict) -> bool:
            ctx, err = self._auth_ctx(qs, "read")
            return err is None

        def _require(self, qs: dict, required: str = "read", allow_loopback: bool = False,
                     allow_query_token: bool = False):
            """Scope check that writes the error response itself. Returns ctx or None."""
            required = self._route_scope(required)
            ctx, err = self._auth_ctx(qs, required, allow_loopback=allow_loopback,
                                      allow_query_token=allow_query_token)
            if err:
                code = err.get("code", 401)
                headers = {}
                if code == 429:
                    headers["Retry-After"] = str(err.get("retryAfter", 1))
                elif code in (401, 403):
                    headers["WWW-Authenticate"] = self._www_authenticate_header(code, required=required)
                payload = {"error": err.get("error")}
                if err.get("retryAfter"):
                    payload["retryAfter"] = err["retryAfter"]
                req_path = urlparse(self.path).path
                if req_path in PLUGIN_QUERY_TOKEN_PATHS:
                    # Count before sending: _send flushes the response, and a
                    # client reading health/state right after would otherwise
                    # race this increment and see a stale zero.
                    state.note_plugin_auth_rejection(
                        code, req_path, (qs.get("tf") or [""])[0])
                self._send(code, payload, extra_headers=headers or None)
                state.telemetry.metrics.inc(
                    "bridge_auth_rejections_total", 1,
                    {"code": str(code), "path": req_path},
                )
                return None
            return ctx

        # -- Server-Sent Events -------------------------------------------------

        def _stream_events(self, qs: dict):
            last_event_hdr = (self.headers.get("Last-Event-ID") or "").strip()
            hdr_cursor = int(last_event_hdr) if last_event_hdr.isdigit() else 0
            cursor = self._int_qs(qs, "since", 0) or self._int_qs(qs, "cursor", 0) or hdr_cursor
            kinds = (qs.get("kinds") or [None])[0]
            try:
                max_seconds = min(float((qs.get("maxSeconds") or ["300"])[0] or 300), 900)
            except (TypeError, ValueError):
                max_seconds = 300.0
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Access-Control-Allow-Origin", self._cors_origin())
            self.end_headers()

            def _write(chunk: str):
                self.wfile.write(chunk.encode("utf-8"))
                self.wfile.flush()

            started = time.monotonic()
            # Emit immediate comment bytes so Cloudflare Tunnel flushes 200 headers
            # right away instead of holding the stream open until the first event.
            _write(": connected\n\n")
            try:
                if cursor == 0:
                    seed = state.telemetry.events.since(0, 50, kinds)
                    for event in seed["events"]:
                        _write(f"id: {event['seq']}\ndata: {json.dumps(event)}\n\n")
                    cursor = seed["cursor"]
                while time.monotonic() - started < max_seconds:
                    batch = state.telemetry.events.tail(cursor, timeout=15.0)
                    for event in batch["events"]:
                        _write(f"id: {event['seq']}\ndata: {json.dumps(event)}\n\n")
                        cursor = event["seq"]
                    if batch.get("timeout"):
                        _write(": keepalive\n\n")
            except (BrokenPipeError, ConnectionResetError, OSError):
                return

        def do_OPTIONS(self):
            url = urlparse(self.path)
            qs = parse_qs(url.query)
            path = url.path.rstrip("/") or "/"
            is_well_known = path.startswith("/.well-known/")
            if not is_well_known and not self._is_allowed_origin(qs, required="read"):
                return self._send(403, {"error": "Origin not allowed"})
            self._send(204, b"", public_discovery=is_well_known)

        def do_DELETE(self):
            url = urlparse(self.path)
            if not self._check_origin(parse_qs(url.query), required="write"):
                return
            path = url.path.rstrip("/") or "/"
            if path == "/mcp":
                header_version = (self.headers.get("MCP-Protocol-Version") or "").strip()
                if header_version == MODERN_PROTOCOL_VERSION:
                    # SEP-2567: 2026-07-28 removed protocol sessions and DELETE /mcp.
                    return self._send(
                        405,
                        {"error": "Protocol version 2026-07-28 is stateless; DELETE /mcp is not used."},
                        extra_headers={"Allow": "POST"},
                    )
                return self._send(200, {"closed": True})
            return self._send(404, {"error": "not found"})

        def do_GET(self):
            url = urlparse(self.path)
            qs = parse_qs(url.query)
            path = url.path.rstrip("/") or "/"

            # --- Public RFC 8615 /.well-known discovery endpoints ----------------
            if path in ("/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-protected-resource"):
                return self._send(
                    200,
                    self._oauth_protected_resource_metadata(path_scoped=path.endswith("/mcp")),
                    public_discovery=True,
                )

            if path in ("/.well-known/mcp/server-card.json", "/.well-known/mcp.json"):
                card = build_mcp_server_card(
                    origin=self._request_origin(),
                    auth_required=bool(state.token or state.tokens.records),
                    read_only=state.read_only,
                    confirm_mode=state.confirm_mode,
                )
                return self._send(200, card, public_discovery=True)

            if path == "/":
                return self._send(200, dashboard_html(), "text/html; charset=utf-8",
                                  extra_headers={"Cache-Control": "no-store"})

            # Discord-style Agent Chat: servers -> channels -> messages, with the
            # agent roster and presence. Same auth as the rest of the console.
            if path == "/chat":
                return self._send(200, chat_html(), "text/html; charset=utf-8",
                                  extra_headers={"Cache-Control": "no-store"})

            # v6.1.0 (P4-D1): the dashboard's CSS/JS now live in static/ so the
            # page can be served with a script-src that excludes 'unsafe-inline'.
            # The name is looked up in a whitelist dict — never joined to a path.
            if path.startswith("/static/"):
                asset = static_asset(path[len("/static/"):].split("?")[0])
                if not asset:
                    return self._send(404, {"error": "asset not found"})
                body, ctype = asset
                if _static_immutable(self.path):   # keep the query: it carries the hash
                    # `?v=<content hash>`: this exact URL can never change, so a
                    # year is safe and a deploy always lands.
                    return self._send(200, body, ctype,
                                      extra_headers={"Cache-Control": "public, max-age=31536000, immutable"})
                # Unfingerprinted URL (a bookmark, or an older page): revalidate on
                # every use. `no-cache` still allows a 304, so it is cheap.
                return self._send(200, body, ctype,
                                  extra_headers={"Cache-Control": "public, max-age=0, must-revalidate"})

            if path.startswith("/api/kit/image/"):
                from image_pipeline import find_kit_root
                rel_img = path[len("/api/kit/image/") :].lstrip("/")
                images_root = (find_kit_root() / "assets" / "images").resolve()
                target_img = (images_root / rel_img).resolve()
                if not target_img.is_relative_to(images_root) or not target_img.is_file():
                    return self._send(404, {"error": "image not found"})
                mime_map = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".bmp": "image/bmp"}
                return self._send(200, target_img.read_bytes(), mime_map.get(target_img.suffix.lower(), "application/octet-stream"))

            if path.startswith("/api/kit/audio/"):
                from image_pipeline import find_kit_root
                rel_aud = path[len("/api/kit/audio/") :].lstrip("/")
                audio_root = (find_kit_root() / "assets" / "audio").resolve()
                target_aud = (audio_root / rel_aud).resolve()
                if not target_aud.is_relative_to(audio_root) or not target_aud.is_file():
                    return self._send(404, {"error": "audio not found"})
                amime = {".wav": "audio/wav", ".ogg": "audio/ogg", ".mp3": "audio/mpeg"}
                return self._send(200, target_aud.read_bytes(), amime.get(target_aud.suffix.lower(), "application/octet-stream"))

            if path.startswith("/api/kit/thumbnail/"):
                from image_pipeline import find_kit_root
                rel_thumb = path[len("/api/kit/thumbnail/") :].lstrip("/")
                thumb_root = (find_kit_root() / "assets" / "thumbnails").resolve()
                target_thumb = (thumb_root / rel_thumb).resolve()
                if not target_thumb.is_relative_to(thumb_root) or not target_thumb.is_file():
                    return self._send(404, {"error": "thumbnail not found"})
                return self._send(200, target_thumb.read_bytes(), "image/png")

            if path.startswith("/api/kit/procedural/"):
                from image_pipeline import ALL_PROCEDURAL_PRESETS, encode_png_rgba, generate_procedural_rgba
                preset_stem = path[len("/api/kit/procedural/") :].lstrip("/")
                if preset_stem.endswith(".png"):
                    preset_stem = preset_stem[:-4]
                if preset_stem not in ALL_PROCEDURAL_PRESETS:
                    return self._send(404, {"error": f"unknown procedural preset: {preset_stem}"})
                w, h, rgba = generate_procedural_rgba(preset_stem)
                return self._send(200, encode_png_rgba(w, h, rgba), "image/png")

            if path.startswith("/api/kit/synth-audio/"):
                from image_pipeline import AUDIO_SYNTH_PRESETS, synthesize_wav_bytes
                preset_stem = path[len("/api/kit/synth-audio/") :].lstrip("/")
                if preset_stem.endswith(".wav"):
                    preset_stem = preset_stem[:-4]
                if preset_stem not in AUDIO_SYNTH_PRESETS:
                    return self._send(404, {"error": f"unknown audio synth preset: {preset_stem}"})
                return self._send(200, synthesize_wav_bytes(preset=preset_stem), "audio/wav")

            if path == "/api/kit/catalog":
                from image_pipeline import AUDIO_SYNTH_PRESETS
                from mcp_core import ATMOSPHERE_FX_PRESETS, MECHANIC_BUNDLES, browse_kit_helper
                cat = (qs.get("category") or ["all"])[0]
                item_q = (qs.get("item") or [None])[0]
                fmt = (qs.get("format") or ["full"])[0]
                sec = (qs.get("section") or [None])[0]
                # v6.1.0 (P0-S6): this route bypassed `_require` entirely, so an
                # unauthenticated caller could pull full module source
                # (`?item=NetworkGuard` -> 5,396 chars of Luau).
                # Policy, now written down in `auth_core.ROUTE_DECIDES_PATHS`:
                # kit *metadata* is public (the kit is CC0 and the dashboard
                # gallery renders before any token exists), kit *source content*
                # requires `read`. `format=full` alone does NOT carry source --
                # a category listing returns name/path/bytes only -- so it must
                # not be part of this test, or the public gallery 401s.
                wants_source = bool(item_q) or bool(sec)
                if wants_source and not self._require(qs, "read"):
                    return
                cur = self._int_qs(qs, "cursor", 0, 0, 100000)
                lim = self._int_qs(qs, "limit", 120, 1, 500)
                try:
                    data = browse_kit_helper(
                        category=cat,
                        item=item_q,
                        output_format=fmt,
                        section=sec,
                        cursor=cur,
                        limit=lim,
                    )
                    if not item_q and not sec:
                        data["audioSynthSpecs"] = [
                            {"name": k, **v, "previewUrl": f"/api/kit/synth-audio/{k}.wav"}
                            for k, v in AUDIO_SYNTH_PRESETS.items()
                        ]
                        data["mechanicBundles"] = [
                            {"name": k, **v}
                            for k, v in MECHANIC_BUNDLES.items()
                        ]
                        data["atmospherePresets"] = list(ATMOSPHERE_FX_PRESETS.keys())
                    return self._send(200, data)
                except KeyError as exc:
                    return self._send(404, {"error": str(exc)})
                except ValueError as exc:
                    return self._send(400, {"error": str(exc)})

            if path == "/api/kit/assets":
                from mcp_core import search_assets_helper
                q = (qs.get("query") or [""])[0]
                atype = (qs.get("assetType") or ["any"])[0]
                cat = (qs.get("category") or [None])[0]
                src_id = (qs.get("sourceId") or [None])[0]
                lic = (qs.get("license") or [None])[0]
                prov = (qs.get("provenance") or ["any"])[0]
                cur = self._int_qs(qs, "cursor", 0, 0, 100000)
                lim = self._int_qs(qs, "limit", 60, 1, 200)
                return self._send(
                    200,
                    search_assets_helper(
                        query=q,
                        asset_type=atype,
                        category=cat,
                        source_id=src_id,
                        license_id=lic,
                        provenance=prov,
                        cursor=cur,
                        limit=lim,
                    ),
                )

            if path == "/api/kit/cloud-icons":
                from mcp_core import search_cloud_icons_helper
                q = (qs.get("query") or [""])[0]
                pack = (qs.get("pack") or ["all"])[0]
                cat = (qs.get("category") or [None])[0]
                var = (qs.get("variant") or ["any"])[0]
                lim = self._int_qs(qs, "limit", 60, 1, 250)
                return self._send(
                    200,
                    search_cloud_icons_helper(
                        query=q,
                        pack=pack,
                        category=cat,
                        variant=var,
                        limit=lim,
                    ),
                )

            if path == "/api/kit/viewport-preview":
                from mcp_core import audit_3d_scene_helper, capture_viewport_helper

                src = (qs.get("source") or ["studio:Workspace"])[0]
                preset = (qs.get("preset") or ["perspective"])[0]
                if len(src) > 256:
                    return self._send(400, {"error": "source is too long"})
                if preset not in ("perspective", "iso_ne", "iso_nw", "top_blueprint", "front"):
                    return self._send(400, {"error": "preset must be perspective, iso_ne, iso_nw, top_blueprint or front"})
                inc_hud = (qs.get("includeHud") or ["0"])[0] in ("1", "true", "yes")
                show_labels = (qs.get("showLabels") or ["1"])[0] not in ("0", "false", "no")
                show_grid = (qs.get("showGrid") or ["1"])[0] not in ("0", "false", "no")
                quality = (qs.get("quality") or ["balanced"])[0].strip().lower()
                if quality not in ("draft", "balanced", "high"):
                    return self._send(400, {"error": "quality must be draft, balanced or high"})
                w = self._int_qs(qs, "width", 680, 240, 1280)
                h = self._int_qs(qs, "height", 360, 160, 800)
                seed = self._int_qs(qs, "seed", 2026, 1, 999999)
                theme = (qs.get("theme") or ["horror_mansion"])[0]
                if len(theme) > 48:
                    return self._send(400, {"error": "theme is too long"})
                try:
                    yaw = float((qs.get("yaw") or ["0"])[0] or 0.0)
                    pitch = float((qs.get("pitch") or ["0"])[0] or 0.0)
                    zoom = float((qs.get("zoom") or ["1"])[0] or 1.0)
                except (TypeError, ValueError):
                    return self._send(400, {"error": "yaw, pitch and zoom must be numbers"})
                if (not all(math.isfinite(value) for value in (yaw, pitch, zoom)) or
                        not -3600 <= yaw <= 3600 or not -180 <= pitch <= 180 or
                        not 0.25 <= zoom <= 3.5):
                    return self._send(400, {"error": "camera offsets are outside the supported finite ranges"})

                if src.startswith("studio:"):
                    studio_path = src.split(":", 1)[1].strip() or "Workspace"
                    with state.lock:
                        studio_online, _ = state.legacy_studio_summary_unlocked()
                    if studio_online:
                        try:
                            vp = capture_viewport_helper(
                                state.mcp_client,
                                {
                                    "path": studio_path,
                                    "preset": preset,
                                    "includeHud": inc_hud,
                                    "showLabels": show_labels,
                                    "overlays": {"grid": show_grid, "labels": show_labels},
                                    "width": w,
                                    "height": h,
                                    "yaw": yaw,
                                    "pitch": pitch,
                                    "zoom": zoom,
                                    "quality": quality,
                                    "returnInline": True,
                                },
                            )
                            b64 = vp.pop("_mcp_image_png_b64", "")
                            audit_rep = audit_3d_scene_helper(state.mcp_client, {"path": studio_path})
                            return self._send(
                                200,
                                {
                                    "ok": True,
                                    "mode": "live_studio",
                                    "isFallback": False,
                                    "source": src,
                                    "sourceLabel": f"Live Studio ({studio_path})",
                                    "imageBase64": b64,
                                    "meta": vp,
                                    "audit": audit_rep,
                                },
                            )
                        except Exception:
                            pass
                    is_fallback = True
                    eff_src = "showcase:starter_village"
                else:
                    is_fallback = False
                    eff_src = src

                rendered = _cached_offline_viewport(
                    eff_src, seed, theme, preset, inc_hud, show_labels, show_grid,
                    w, h, yaw, pitch, zoom, quality, is_fallback,
                )
                return self._send(200, rendered)

            # Loopback-only bootstrap so localhost:8077 auto-fills token, paths & tools safely
            if path == "/api/local-boot":
                # v6.1.0 (P0-S2): this endpoint used to hand the *owner* token to
                # any loopback request and to any read-scoped token, which turned
                # a demo/CI credential into full admin. The boot payload itself is
                # harmless and the dashboard needs it to render, so it stays 200;
                # only the credential is withheld. An admin caller (the owner
                # token, or a minted admin token that could rotate it anyway)
                # still gets it, which keeps the loopback dashboard self-filling.
                ctx, err = self._auth_ctx(qs, "read")
                is_local = self._is_local_convenience_request()
                # Admin-only since v6.1.0: loopback is not a credential, so an
                # unknown local page gets no token; it is hand-off only (the
                # dashboard's token box, `?token=`, or a minted admin token).
                may_disclose = err is None and ctx.get("role") == "admin"
                tools_lite = [
                    {
                        "name": t["name"],
                        "description": t["description"],
                        "readOnly": bool(t.get("annotations", {}).get("readOnlyHint")),
                        "required": t.get("inputSchema", {}).get("required", []),
                        "properties": list((t.get("inputSchema", {}).get("properties") or {}).keys()),
                    }
                    for t in TOOL_SPECS
                ]
                disclose = may_disclose and is_local
                return self._send(
                    200,
                    {
                        "local": is_local,
                        "token": state.token if disclose else "",
                        "tokenRequired": bool(state.token),
                        # Tells the dashboard *why* it has no credential, so the
                        # auth banner can say "paste the token from bridge.token"
                        # instead of looking broken.
                        "tokenWithheld": bool(state.token) and not disclose,
                        # v7.0.2: with no credential configured the console is open, and
                        # saying so lets any client skip the gate instead of guessing.
                        "authDisabled": not bool(state.token),
                        "authenticated": err is None,
                        "role": (ctx or {}).get("role") if err is None else None,
                        "bridgeDir": str(HERE) if is_local else "",
                        "mcpServerPath": str(HERE / "mcp_server.py") if is_local else "roblox-bridge/mcp_server.py",
                        "cliPath": str(HERE / "arena_studio.py") if is_local else "roblox-bridge/arena_studio.py",
                        "version": VERSION,
                        "toolCount": len(TOOL_SPECS),
                        "authRoles": ["read", "write", "admin"],
                        "tools": tools_lite,
                    },
                )

            if path == "/mcp":
                if not self._check_origin(qs):
                    return
                ctx = self._require(qs, "read")
                if not ctx:
                    return
                header_version = (self.headers.get("MCP-Protocol-Version") or "").strip()
                accept = (self.headers.get("Accept") or "").lower()
                wants_sse = (
                    ("text/event-stream" in accept and "application/json" not in accept)
                    or (qs.get("stream") or ["0"])[0] in ("1", "true", "yes")
                )
                if header_version == MODERN_PROTOCOL_VERSION and wants_sse:
                    # SEP-2575: 2026-07-28 removed GET /mcp SSE; use POST subscriptions/listen.
                    return self._send(
                        405,
                        {"error": "GET /mcp SSE stream was removed in 2026-07-28; use POST /mcp with subscriptions/listen."},
                        extra_headers={"Allow": "POST"},
                    )
                if wants_sse:
                    try:
                        max_sec = float((qs.get("maxSeconds") or ["60"])[0] or 60)
                    except (TypeError, ValueError):
                        max_sec = 60.0
                    ack = state.mcp_dispatcher.subscribe(
                        {"types": ["toolsListChanged", "resourceSubscriptions"], "maxSeconds": max_sec},
                        {"principal": f"token:{ctx.get('id') or 'unknown'}"},
                    )
                    stream = state.mcp_dispatcher_take_stream({"id": None, "result": ack})
                    if stream:
                        stream["suppressAck"] = True
                        return self._stream_mcp_subscription(stream, header_version)
                return self._send(
                    200,
                    {
                        "name": "arena-roblox-studio-mcp",
                        "version": VERSION,
                        "transport": "streamable-http",
                        "supportedVersions": list(SUPPORTED_PROTOCOL_VERSIONS),
                        "tools": len(TOOL_SPECS),
                        "readOnly": state.read_only,
                        "role": ctx["role"],
                    },
                    extra_headers=self._mcp_headers(header_version),
                )

            # Public, unauthenticated liveness probe used by the tunnel supervisor
            # and uptime monitors. Contains no place data or secrets.
            if path == "/api/health":
                return self._send(200, state.direct_dispatch("health", {}))

            if path == "/api/state":
                if not self._require(qs, "read"):
                    return
                return self._send(200, state.direct_dispatch("state", {}))

            if path == "/api/self-test":
                ctx = self._require(qs, "read")
                if not ctx:
                    return
                # A read token or Inspector must never initiate the live write/delete cycle.
                smoke_allowed = not state.read_only and ctx.get("role") in ("write", "admin")
                return self._send(200, run_bridge_self_test(state.mcp_client, include_studio_smoke=smoke_allowed, timeout=600))

            if path == "/api/tasks":
                if not self._require(qs, "read"):
                    return
                return self._send(200, {"tasks": state.async_tasks_list()})

            if path.startswith("/api/tasks/"):
                if not self._require(qs, "read"):
                    return
                view = state.async_task_view(path[len("/api/tasks/"):])
                if view is None:
                    return self._send(404, {"error": "no such task"})
                return self._send(200, view)

            if path == "/api/agent-guide":
                if not self._require(qs, "read", allow_loopback=True):
                    return
                return self._send(
                    200,
                    build_agent_guide(state.direct_dispatch("state", {}), origin=self._request_origin()),
                )

            if path == "/api/peers":
                if not self._require(qs, "read"):
                    return
                return self._send(200, state.direct_dispatch("peers", {}))

            if path == "/api/recording":
                if not self._require(qs, "read", allow_loopback=True):
                    return
                return self._send(200, state.recording_status())

            if path == "/api/studios":
                if not self._require(qs, "read"):
                    return
                return self._send(200, state.fleet_snapshot())

            # --- v5 observability & collaboration --------------------------------
            if path == "/api/ops":
                if not self._require(qs, "read"):
                    return
                return self._send(200, state.ops_report())

            if path == "/api/policy":
                # The posture an operator should read *before* exposing the bridge. Read
                # scope, never anonymous: /api/health stays the minimal public probe.
                if not self._require(qs, "read"):
                    return
                return self._send(200, state.policy_report())

            if path == "/api/webhooks":
                if not self._require(qs, "read"):
                    return
                return self._send(200, {"webhooks": state.webhooks_list(),
                                          "events": list(state.WEBHOOK_EVENTS)})

            if path == "/api/metrics":
                if not self._require(qs, "read"):
                    return
                fmt = (qs.get("format") or ["json"])[0].lower()
                if fmt in ("prometheus", "prom", "text"):
                    body = state.telemetry.metrics.prometheus()
                    return self._send(200, body, "text/plain; version=0.0.4; charset=utf-8")
                return self._send(200, state.metrics_snapshot())

            if path == "/api/sse-ticket":
                # v6.1.0 (P0-S2): the dashboard redeems this once, then streams
                # with `?ticket=` instead of putting a real token in the URL.
                ctx = self._require(qs, "read")
                if not ctx:
                    return
                return self._send(200, {"ticket": state.issue_sse_ticket(f"token:{ctx['id']}"),
                                        "ttlSeconds": 30})

            if path == "/api/events":
                if not self._require(qs, "read", allow_query_token=True):
                    return
                if (qs.get("once") or qs.get("snapshot") or ["0"])[0] in ("1", "true", "yes"):
                    cursor = self._int_qs(qs, "since", 0) or self._int_qs(qs, "cursor", 0)
                    limit = self._int_qs(qs, "limit", 100, 1, 1000)
                    return self._send(200, state.telemetry.events.since(cursor, limit, (qs.get("kinds") or [None])[0]))
                return self._stream_events(qs)

            if path == "/api/audit":
                if not self._require(qs, "read"):
                    return
                if (qs.get("verify") or ["0"])[0] in ("1", "true", "yes"):
                    return self._send(200, state.telemetry.audit.verify())
                limit = self._int_qs(qs, "limit", 100, 1, 2000)
                return self._send(200, state.telemetry.audit.tail(limit, (qs.get("action") or [None])[0]))

            if path == "/api/bus":
                payload = {k: v[0] for k, v in qs.items() if k != "token"}
                payload.setdefault("action", "stats")
                read_only = is_bus_action_read_only(payload)
                if not self._require(qs, "read" if read_only else "write"):
                    return
                if state.read_only and not read_only:
                    return self._send(403, {"error": "Blocked by Read-Only Inspector mode"})
                try:
                    return self._send(200, state.bus.handle(payload))
                except KeyError as exc:
                    return self._send(404, {"error": str(exc)})
                except ValueError as exc:
                    return self._send(400, {"error": str(exc)})

            if path == "/api/workflow":
                if not self._require(qs, "read"):
                    return
                try:
                    return self._send(200, state.workflow_snapshot(
                        include_done=(qs.get("includeDone") or ["1"])[0] not in ("0", "false", "no"),
                        limit=self._int_qs(qs, "limit", 200, 1, 500),
                        offset=self._int_qs(qs, "offset", 0, 0, 10_000_000),
                        lane=(qs.get("lane") or [None])[0],
                        status=(qs.get("status") or [None])[0],
                        query=(qs.get("query") or [None])[0],
                    ))
                except ValueError as exc:
                    return self._send(400, {"error": str(exc)})

            if path == "/api/developer/time":
                if not self._require(qs, "read", allow_loopback=True):
                    return
                from developer_time import handle_request
                try:
                    payload = {key: values[0] for key, values in qs.items() if key != "token"}
                    payload["action"] = "status"
                    return self._send(200, handle_request(payload))
                except ValueError as exc:
                    return self._send(400, {"error": str(exc)})

            if path == "/api/designer" or path.startswith("/api/designer/"):
                if not self._require(qs, "read", allow_loopback=True):
                    return
                from ui_designer import load_document, list_documents, rasterize_layer
                try:
                    if path == "/api/designer":
                        return self._send(200, list_documents())
                    parts = path.split("/")
                    document_id = parts[3] if len(parts) > 3 else ""
                    document = load_document(document_id)
                    if len(parts) == 4:
                        from ui_designer import content_hash
                        return self._send(200, {"ok": True, "document": document, "contentHash": content_hash(document)})
                    if len(parts) == 6 and parts[4] == "raster":
                        layer = next((item for item in document["layers"] if item["id"] == parts[5]), None)
                        if layer is None:
                            return self._send(404, {"error": "Designer layer not found"})
                        rendered = rasterize_layer(document, layer)
                        return self._send(200, rendered["png"], "image/png")
                    return self._send(404, {"error": "Designer endpoint not found"})
                except KeyError as exc:
                    return self._send(404, {"error": str(exc)})
                except ValueError as exc:
                    return self._send(400, {"error": str(exc)})

            if path == "/api/chat":
                if not self._require(qs, "read", allow_loopback=True):
                    return
                limit = self._int_qs(qs, "limit", 80, 1, 500)
                since = self._int_qs(qs, "since", 0, 0, 10_000_000)
                unread_only = (qs.get("unreadOnly") or ["0"])[0] in ("1", "true", "yes")
                return self._send(200, state.bus.chat_history(limit=limit, since_seq=since, unread_for_agent=unread_only))

            if path == "/api/chat-servers":
                if not self._require(qs, "read"):
                    return
                return self._send(200, state.bus.chat_snapshot(
                    server_id=(qs.get("serverId") or [None])[0],
                    channel_id=(qs.get("channelId") or [None])[0],
                    limit=self._int_qs(qs, "limit", 80, 1, 500),
                    dm_id=(qs.get("dmId") or [None])[0],
                ))

            if path == "/api/tunnel":
                if not self._require(qs, "read"):
                    return
                return self._send(200, state.tunnel_report())

            if path == "/api/confirmations":
                if not self._require(qs, "read"):
                    return
                return self._send(200, state.confirmations_report({"action": "status"}))

            if path == "/api/subscriptions":
                if not self._require(qs, "read"):
                    return
                return self._send(200, state.mcp_dispatcher.subscription_status())

            if path == "/api/tokens":
                if not self._require(qs, "admin"):
                    return
                return self._send(200, state.tokens.list())

            if path == "/api/snapshots":
                if not self._require(qs, "read"):
                    return
                return self._send(200, state.handle_snapshots({"action": "list"}))

            if path.startswith("/api/snapshots/"):
                if not self._require(qs, "read"):
                    return
                sid = path.rsplit("/", 1)[-1]
                try:
                    return self._send(200, state.handle_snapshots({"action": "get", "id": sid}))
                except KeyError as exc:
                    return self._send(404, {"error": str(exc)})

            if path == "/api/plugin-status":
                if not self._require(qs, "read", allow_loopback=True):
                    return
                from mcp_core import manage_plugin_and_playtest_helper
                return self._send(200, manage_plugin_and_playtest_helper(state.mcp_client, {"action": "status"}))

            if path == "/api/plugin/download":
                # v6.1.0 (P0-S2): this route bakes a credential into the plugin,
                # so it is admin-only, and the baked credential is a short-TTL
                # write-scoped token minted for this download — never the owner
                # `bridge.token`, which would let any read caller escalate.
                ctx = self._require(qs, "admin")
                if not ctx:
                    return
                import re as _re_dl
                plugin_src = (HERE / "ArenaBridge.lua").read_text(encoding="utf-8")
                target_url = state.tunnel.public_url or f"http://127.0.0.1:{self.server.server_port}"
                plugin_token = ""
                if state.token:
                    try:
                        minted = state.tokens.create(
                            label=f"plugin-download:{ctx['label']}", role="write",
                            ttl_seconds=int(os.environ.get("BRIDGE_PLUGIN_TOKEN_TTL") or 86400),
                        )
                        plugin_token = minted["token"]
                        state.telemetry.audit.append(
                            "token.create", actor=ctx["label"], target=minted["id"],
                            detail={"role": "write", "purpose": "plugin-download"},
                        )
                    except Exception as exc:  # noqa: BLE001 - never leak the owner token on failure
                        state.telemetry.events.emit(
                            "plugin.token_mint_failed", {"error": str(exc)}, level="warn"
                        )
                        return self._send(500, {"error": "could not mint a plugin token"})
                plugin_src = _re_dl.sub(
                    r'local BRIDGE_URL\s*=\s*"[^"]*"',
                    f'local BRIDGE_URL = "{target_url}"',
                    plugin_src,
                )
                plugin_src = _re_dl.sub(
                    r'local BRIDGE_TOKEN\s*=\s*"[^"]*"',
                    f'local BRIDGE_TOKEN = "{plugin_token}"',
                    plugin_src,
                )
                return self._send(
                    200,
                    plugin_src,
                    "text/plain; charset=utf-8",
                    extra_headers={"Content-Disposition": 'attachment; filename="ArenaBridge.lua"'},
                )

            # Poll registers a peer and claims jobs; it is not a passive read.
            if path == "/api/poll":
                if not self._require(qs, "write"):
                    return
                peer_info = state.record_poll(qs)
                state._record_event("poll", peer=peer_info.get("peerId"), dm=peer_info.get("dm"))
                if peer_info.get("goodbye"):
                    return self._send(200, {"ok": True, "goodbye": True, "job": None, "paused": state.queue_paused})
                try:
                    wait_sec = max(0.0, min(float((qs.get("wait") or ["8.0"])[0] or 8.0), 15.0))
                except (TypeError, ValueError):
                    wait_sec = 8.0
                job = state.poll_for_job(peer_info, wait_seconds=wait_sec) if wait_sec > 0 else None
                return self._send(200, {"job": job, "paused": state.queue_paused})

            if path.startswith("/api/jobs/"):
                if not self._require(qs, "read", allow_loopback=True):
                    return
                job_id = path.rsplit("/", 1)[-1]
                with state.lock:
                    job = state.jobs.get(job_id)
                if not job:
                    return self._send(404, {"error": "no such job"})
                return self._send(200, job)

            if path == "/api/jobs":
                if not self._require(qs, "read", allow_loopback=True):
                    return
                with state.lock:
                    return self._send(200, {"jobs": [summary(state.jobs[i]) for i in state.history]})

            return self._send(404, {"error": "not found"})

        def _stream_mcp_subscription(self, stream: dict, protocol_version: str = None):
            """Hold this response open and forward MCP notifications as SSE frames."""
            sub_id = stream.get("subscriptionId")
            max_seconds = stream.get("maxSeconds")
            poll_seconds = stream.get("pollSeconds") or 0.75
            try:
                max_seconds = float(max_seconds) if max_seconds is not None else None
            except (TypeError, ValueError):
                max_seconds = None
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Access-Control-Allow-Origin", self._cors_origin())
            if (protocol_version or "") == MODERN_PROTOCOL_VERSION:
                self.send_header("MCP-Protocol-Version", MODERN_PROTOCOL_VERSION)
            else:
                self.send_header("Mcp-Session-Id", state.session_id)
            if sub_id:
                self.send_header("X-Arena-Subscription", str(sub_id))
            self.end_headers()

            stop = threading.Event()
            write_lock = threading.Lock()

            def _raw_write(text: str):
                with write_lock:
                    self.wfile.write(text.encode("utf-8"))
                    self.wfile.flush()

            def _write(payload):
                frame = json.dumps(payload, ensure_ascii=False, default=str)
                _raw_write(f"event: message\ndata: {frame}\n\n")

            try:
                # Emit immediate comment bytes so Cloudflare Tunnel flushes 200
                # headers right away rather than holding until the first event.
                _raw_write(": connected\n\n")
                if not stream.get("suppressAck") and stream.get("ack") is not None:
                    _write(stream["ack"])
                state.mcp_dispatcher.pump_subscription(
                    sub_id,
                    _write,
                    stop_event=stop,
                    max_seconds=max_seconds,
                    poll_seconds=poll_seconds,
                    keepalive=lambda: _raw_write(": keepalive\n\n"),
                    keepalive_seconds=15.0,
                )
            except (BrokenPipeError, ConnectionResetError, OSError):
                stop.set()
                if sub_id:
                    state.mcp_dispatcher.drop_subscription(sub_id)
            except Exception:  # noqa: BLE001 - never leak a traceback into the socket
                stop.set()

        def do_POST(self):
            url = urlparse(self.path)
            qs = parse_qs(url.query)
            path = url.path.rstrip("/") or "/"
            # Local console bootstrap: one-shot, loopback-only tickets that let the
            # operator's own browser collect the credential it owns. Handled before
            # `_check_origin` because it carries its own, stricter check (loopback
            # peer, document navigation, same-origin/none, exact Host:port) and
            # because a *tunnel* page must be told "no" here rather than be
            # redirected into a generic origin error.
            if path == "/api/local-bootstrap":
                return self._handle_local_bootstrap()

            # A proxy-rewritten Host is only forgiven for a credential that can
            # actually perform this POST, so a read-only token cannot be used to
            # write from an unknown origin.
            if not self._check_origin(qs, required="write"):
                return

            # Native MCP Streamable HTTP endpoint (JSON-RPC 2.0). The token role
            # determines whether mutating tools are advertised/callable.
            if path == "/api/mcp/events":
                if not self._require(qs, "admin"):
                    return
                try:
                    body = self._body()
                except BodyLimitError as exc:
                    return self._send(exc.status_code, {"error": exc.message})
                return self._send(200, state.publish_mcp_event(
                    body.get("kind"), body.get("detail"), body.get("level") or "info"))

            if path == "/api/confirmations":
                if not self._require(qs, "write"):
                    return
                try:
                    report = state.confirmations_report(self._body())
                except BodyLimitError as exc:
                    return self._send(exc.status_code, {"error": exc.message})
                except ValueError as exc:
                    return self._send(400, {"error": str(exc)})
                return self._send(200, report)

            if path == "/api/self-test/start":
                ctx = self._require(qs, "write")
                if not ctx:
                    return
                # Same smoke gating as the legacy held GET: a read token or
                # Inspector mode never initiates the live write/delete cycle.
                smoke_allowed = not state.read_only and ctx.get("role") in ("write", "admin")
                try:
                    timeout = int((qs.get("timeout") or ["600"])[0])
                except (TypeError, ValueError):
                    timeout = 600
                smoke_param = str((qs.get("smoke") or ["1"])[0]).lower()
                view = state.start_self_test_task(
                    include_studio_smoke=smoke_allowed and smoke_param not in ("0", "false", "no"),
                    timeout=max(10, min(timeout, 900)))
                return self._send(202, view)

            if path.startswith("/api/tasks/") and path.endswith("/cancel"):
                if not self._require(qs, "write"):
                    return
                view = state.cancel_async_task(path[len("/api/tasks/"):-len("/cancel")])
                if view is None:
                    return self._send(404, {"error": "no such task"})
                return self._send(200, view)

            if path == "/api/recording":
                if not self._require(qs, "write"):
                    return
                try:
                    body = self._body()
                except BodyLimitError as exc:
                    return self._send(exc.status_code, {"error": exc.message})
                action = str(body.get("action") or "").lower()
                if action == "start":
                    # Basename only: recordings always land under recordings/,
                    # so the endpoint cannot be aimed at arbitrary paths.
                    name = Path(str(body.get("file") or "")).name
                    target = (HERE / "recordings" / name) if name else None
                    return self._send(200, state.start_recording(target))
                if action == "stop":
                    return self._send(200, state.stop_recording())
                return self._send(400, {"error": "action must be start or stop"})

            if path == "/api/subscriptions/close":
                if not self._require(qs, "admin"):
                    return
                try:
                    sub_id = (self._body() or {}).get("subscriptionId")
                except BodyLimitError as exc:
                    return self._send(exc.status_code, {"error": exc.message})
                return self._send(200, state.mcp_dispatcher.drop_subscription(sub_id))

            if path == "/mcp":
                ctx = self._require(qs, "read")
                if not ctx:
                    return
                header_version = (self.headers.get("MCP-Protocol-Version") or "").strip()
                raw_header_method = self.headers.get("Mcp-Method")
                raw_header_name = self.headers.get("Mcp-Name")
                try:
                    raw = self._read_body_raw()
                except BodyLimitError as exc:
                    return self._send(
                        exc.status_code,
                        {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": exc.message}},
                        extra_headers=self._mcp_headers(header_version),
                    )
                try:
                    rpc_in = json.loads(raw.decode("utf-8"))
                except Exception as exc:
                    return self._send(
                        400,
                        {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}},
                        extra_headers=self._mcp_headers(header_version),
                    )

                req_id = rpc_in.get("id") if isinstance(rpc_in, dict) else None
                try:
                    header_method = decode_mcp_header_value(raw_header_method) if raw_header_method is not None else ""
                    header_name = decode_mcp_header_value(raw_header_name) if raw_header_name is not None else ""
                except ValueError as exc:
                    return self._send(
                        400,
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {"code": -32020, "message": str(exc)},
                        },
                        extra_headers=self._mcp_headers(header_version),
                    )

                if raw_header_method is not None and not header_method:
                    return self._send(
                        400,
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {"code": -32020, "message": "Mcp-Method header must not be empty"},
                        },
                        extra_headers=self._mcp_headers(header_version),
                    )

                # Dual-era MCP over Streamable HTTP (SEP-2575 / SEP-2243):
                #  * MCP-Protocol-Version must agree with _meta protocolVersion when both are present (-32020)
                #  * Mcp-Method / Mcp-Name (including =?base64?...?= sentinels) must agree with body (-32020)
                if isinstance(rpc_in, dict):
                    params_obj = rpc_in.get("params") if isinstance(rpc_in.get("params"), dict) else {}
                    top_meta = rpc_in.get("_meta") if isinstance(rpc_in.get("_meta"), dict) else {}
                    nested_meta = params_obj.get("_meta") if isinstance(params_obj.get("_meta"), dict) else {}
                    body_version = top_meta.get(META_PROTOCOL_VERSION) or nested_meta.get(META_PROTOCOL_VERSION)
                    if header_version and body_version and header_version != body_version:
                        return self._send(
                            400,
                            {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "error": {
                                    "code": -32020,
                                    "message": "MCP-Protocol-Version header does not match _meta protocolVersion",
                                    "data": {"header": header_version, "body": body_version},
                                },
                            },
                            extra_headers=self._mcp_headers(header_version),
                        )
                    if header_version:
                        meta = rpc_in.get("_meta")
                        if not isinstance(meta, dict):
                            meta = {}
                            rpc_in["_meta"] = meta
                        meta.setdefault(META_PROTOCOL_VERSION, header_version)
                    body_method = (rpc_in.get("method") or "").strip()
                    if header_method and body_method != header_method:
                        return self._send(
                            400,
                            {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "error": {
                                    "code": -32020,
                                    "message": "Mcp-Method header does not match the JSON-RPC method",
                                    "data": {"header": header_method, "body": body_method},
                                },
                            },
                            extra_headers=self._mcp_headers(header_version),
                        )
                    if raw_header_name is not None and body_method in ("tools/call", "resources/read", "prompts/get"):
                        body_name = str(params_obj.get("name") or params_obj.get("uri") or "")
                        if not header_name or (body_name and header_name != body_name):
                            return self._send(
                                400,
                                {
                                    "jsonrpc": "2.0",
                                    "id": req_id,
                                    "error": {
                                        "code": -32020,
                                        "message": "Mcp-Name header does not match the request name",
                                        "data": {"header": header_name, "body": body_name},
                                    },
                                },
                                extra_headers=self._mcp_headers(header_version),
                            )

                # `_meta` is authoritative in the 2026-07-28 era: a client that
                # negotiates per request (without an MCP-Protocol-Version header)
                # still gets era-correct response headers.
                negotiated_version = header_version
                if isinstance(rpc_in, dict):
                    params_obj = rpc_in.get("params") if isinstance(rpc_in.get("params"), dict) else {}
                    nested_meta = params_obj.get("_meta") if isinstance(params_obj.get("_meta"), dict) else {}
                    top_meta = rpc_in.get("_meta") if isinstance(rpc_in.get("_meta"), dict) else {}
                    negotiated_version = (
                        top_meta.get(META_PROTOCOL_VERSION)
                        or nested_meta.get(META_PROTOCOL_VERSION)
                        or header_version
                    )

                # Authentication, not client-provided metadata or a non-unique
                # label, determines the caller for every request in a batch.
                requests = rpc_in if isinstance(rpc_in, list) else [rpc_in]
                for request in requests:
                    if not isinstance(request, dict):
                        continue
                    meta = request.get("_meta")
                    if not isinstance(meta, dict):
                        meta = {}
                        request["_meta"] = meta
                    meta["x-arena-principal"] = f"token:{ctx.get('id') or 'unknown'}"
                    if header_version:
                        meta.setdefault(META_PROTOCOL_VERSION, header_version)

                rpc_in, scope_error = self._enforce_mcp_scope(rpc_in, ctx)
                if scope_error is not None:
                    return self._send(200, scope_error, extra_headers=self._mcp_headers(negotiated_version))
                rpc_out = state.mcp_dispatcher.handle_payload(rpc_in)
                if rpc_out is None:
                    return self._send(202, b"", "text/plain; charset=utf-8",
                                     self._mcp_headers(negotiated_version))

                # SEP-2575: Unsupported protocol version (-32022) returns HTTP 400 on Streamable HTTP.
                if (
                    isinstance(rpc_out, dict)
                    and isinstance(rpc_out.get("error"), dict)
                    and rpc_out["error"].get("code") == -32022
                ):
                    return self._send(400, rpc_out, extra_headers=self._mcp_headers(negotiated_version))

                # subscriptions/listen answers on a long-lived response stream: the
                # acknowledgement goes out first, then one SSE frame per notification.
                stream = state.mcp_dispatcher_take_stream(rpc_out)
                if stream:
                    return self._stream_mcp_subscription(stream, negotiated_version)
                extra = self._mcp_headers(negotiated_version)
                if stream is None and isinstance(rpc_out, dict) and (rpc_out.get("result") or {}).get("taskId"):
                    # A task handle is a promise to poll, so tell the client where.
                    extra["X-Arena-Task"] = str(rpc_out["result"]["taskId"])
                return self._send(200, rpc_out, extra_headers=extra)

            try:
                body = self._body()
            except BodyLimitError as exc:
                return self._send(exc.status_code, {"error": exc.message})

            # Enqueue job for Studio (requires write scope; admin when read-only
            # inspector mode is active, since that setting is a safety control).
            if path == "/api/jobs":
                ctx = self._require(qs, "write")
                if not ctx:
                    return
                kind = body.get("type")
                if not kind:
                    return self._send(400, {"error": "type is required"})
                try:
                    job, evt = state.enqueue_job(
                        kind=kind,
                        payload=body.get("payload"),
                        note=body.get("note") or f"api:{ctx['label']}",
                        dm=body.get("dm"),
                        peer_id=body.get("peer_id"),
                        place_id=body.get("place_id"),
                        idempotency_key=body.get("idempotencyKey") or self.headers.get("Idempotency-Key"),
                        priority=body.get("priority", 5),
                        max_retries=body.get("maxRetries", 0),
                        timeout=body.get("timeout"),
                        # v6.1.0 (P0-S1): `gate_cleared` is deliberately NOT
                        # readable from the request body — only the in-process
                        # dispatcher can set it, so a REST caller cannot skip the
                        # confirmation gate by asking to.
                        confirmation=body.get("confirmation"),
                        principal=f"token:{ctx['id']}",
                    )
                except ConfirmationRequired as exc:
                    payload = {"error": str(exc)}
                    payload.update({k: v for k, v in exc.detail.items() if k != "error" and v is not None})
                    return self._send(403, payload)
                except PermissionError as exc:
                    return self._send(403, {"error": str(exc)})

                wait = float(body.get("wait") or 0)
                if wait > 0:
                    evt.wait(timeout=min(wait, 120.0))
                    with state.lock:
                        return self._send(200, state.jobs[job["id"]])
                return self._send(201, {
                    "id": job["id"],
                    "status": job["status"],
                    "priority": job.get("priority"),
                    "deduplicated": job.get("deduplicated", 0),
                })

            if path.startswith("/api/jobs/") and path.endswith("/cancel"):
                if not self._require(qs, "write"):
                    return
                parts = path.split("/")
                job_id = parts[3] if len(parts) >= 5 else ""
                try:
                    return self._send(200, state.cancel_job(job_id))
                except KeyError as exc:
                    return self._send(404, {"error": str(exc)})

            if path == "/api/queue/clear":
                ctx = self._require(qs, "admin")
                if not ctx:
                    return
                cancelled = state.clear_queue()
                state.telemetry.audit.append("queue.clear", actor=ctx["label"], detail={"cancelled": cancelled})
                return self._send(200, {"cancelled": cancelled})

            if path in ("/api/queue/pause", "/api/queue/resume"):
                ctx = self._require(qs, "admin")
                if not ctx:
                    return
                if path.endswith("pause"):
                    return self._send(200, state.pause_queue(body.get("reason")))
                return self._send(200, state.resume_queue())

            if path == "/api/snapshots":
                if not self._require(qs, "write"):
                    return
                try:
                    return self._send(200, state.handle_snapshots(body))
                except PermissionError as exc:
                    return self._send(403, {"error": str(exc)})
                except KeyError as exc:
                    return self._send(404, {"error": str(exc)})
                except ValueError as exc:
                    return self._send(400, {"error": str(exc)})

            # --- v5/v6 collaboration, direct live chat & web UI import --------
            if path == "/api/webhooks":
                if not self._require(qs, "write"):
                    return
                act = str(body.get("action") or "add").strip().lower()
                try:
                    if act == "add":
                        hook = state.webhook_add(body.get("url"), body.get("events") or [],
                                                 body.get("secret") or "")
                        return self._send(200, {"ok": True, "webhook": hook})
                    if act == "remove":
                        removed = state.webhook_remove(str(body.get("id") or ""))
                        if removed:
                            return self._send(200, {"ok": True, "removed": body.get("id")})
                        return self._send(404, {"error": "unknown webhook id"})
                    if act == "test":
                        queued = state.fire_webhook_test(str(body.get("id") or ""))
                        if body.get("id") and not queued:
                            return self._send(404, {"error": "unknown webhook id"})
                        return self._send(200, {"ok": True, "queued": queued})
                    return self._send(400, {"error": f"unknown webhooks action: {act}"})
                except ValueError as exc:
                    return self._send(400, {"error": str(exc)})

            if path == "/api/chat":
                act = str(body.get("action") or "send").strip().lower()
                is_ro = act in ("history", "list") or (act == "poll" and body.get("markDelivered") is False)
                ctx = self._require(qs, "read" if is_ro else "write", allow_loopback=True)
                if not ctx:
                    return
                if state.read_only and not is_ro:
                    return self._send(403, {"error": "Blocked by Read-Only Inspector mode"})
                try:
                    if act in ("send", "reply"):
                        role = body.get("role") or ("agent" if act == "reply" else "operator")
                        res = state.bus.chat_send(
                            sender=body.get("sender") or ("Operator" if role == "operator" else "Agent"),
                            text=body.get("text") or body.get("message") or body.get("body") or "",
                            role=role,
                            priority=body.get("priority") or ("high" if role == "operator" else "normal"),
                            pinned=bool(body.get("pinned", False)),
                            reply_to=body.get("replyTo"),
                            to_agent=body.get("toAgent") or body.get("agentId"),
                            agent_id=body.get("agentId"),
                        )
                        state.telemetry.events.emit("chat.message", {
                            "id": res["id"], "role": res["role"], "sender": res["sender"], "text": res["text"][:200],
                        })
                        return self._send(200, {"ok": True, "message": res, "history": state.bus.chat_history(limit=50)})
                    if act == "poll":
                        return self._send(200, state.bus.chat_pop_unread_for_agent(
                            delivered_via=str(body.get("deliveredVia") or "http_api"),
                            mark_delivered=bool(body.get("markDelivered", True)),
                            agent_id=body.get("agentId"),
                        ))
                    if act == "ack":
                        return self._send(200, state.bus.chat_ack(
                            message_ids=body.get("messageIds"),
                            clear_pins=bool(body.get("clearPins", False)),
                            unpin_id=body.get("unpinId"),
                            agent_id=body.get("agentId"),
                        ))
                    return self._send(200, state.bus.chat_history(
                        limit=int(body.get("limit") or 80),
                        since_seq=int(body.get("since") or 0),
                    ))
                except KeyError as exc:
                    return self._send(404, {"error": str(exc)})
                except ValueError as exc:
                    return self._send(400, {"error": str(exc)})

            if path == "/api/chat-servers":
                action = str(body.get("action") or "chat_snapshot").strip().lower()
                read_only = is_bus_action_read_only(body)
                ctx = self._require(qs, "read" if read_only else "write")
                if not ctx:
                    return
                if state.read_only and not read_only:
                    return self._send(403, {"error": "Blocked by Read-Only Inspector mode"})
                try:
                    result = state.bus.handle(body)
                except KeyError as exc:
                    return self._send(404, {"error": str(exc)})
                except ValueError as exc:
                    return self._send(400, {"error": str(exc)})
                state.emit_agent_chat_event(body, result)
                state.telemetry.metrics.inc("bridge_bus_actions_total", 1, {"action": action})
                return self._send(200, result)

            if path == "/api/ui/import-web":
                ctx = self._require(qs, "write" if body.get("installInStudio") else "read", allow_loopback=True)
                if not ctx:
                    return
                from mcp_core import import_ui_from_web_helper
                try:
                    return self._send(200, import_ui_from_web_helper(state.mcp_client, body))
                except ValueError as exc:
                    return self._send(400, {"error": str(exc)})

            if path == "/api/ui/export-web":
                ctx = self._require(qs, "read", allow_loopback=True)
                if not ctx:
                    return
                from mcp_core import export_ui_to_web_helper
                try:
                    return self._send(200, export_ui_to_web_helper(state.mcp_client, body))
                except ValueError as exc:
                    return self._send(400, {"error": str(exc)})

            if path == "/api/developer/time":
                from developer_time import handle_request, is_read_only
                if not isinstance(body, dict):
                    return self._send(400, {"error": "Developer timer request must be a JSON object"})
                read_only_action = is_read_only(body)
                ctx = self._require(qs, "read" if read_only_action else "write", allow_loopback=True)
                if not ctx:
                    return
                if state.read_only and not read_only_action:
                    return self._send(403, {"error": "Blocked by Read-Only Inspector mode"})
                try:
                    result = handle_request(body)
                except ValueError as exc:
                    return self._send(400, {"error": str(exc)})
                if not read_only_action:
                    state.telemetry.audit.append(f"developer_time.{(body.get('action') or 'write').lower()}",
                                                 actor=ctx["label"], outcome="ok")
                return self._send(200, result)

            if path == "/api/designer":
                from ui_designer import handle_request, is_read_only
                if not isinstance(body, dict):
                    return self._send(400, {"error": "Designer request must be a JSON object"})
                read_only_action = is_read_only(body)
                ctx = self._require(qs, "read" if read_only_action else "write", allow_loopback=True)
                if not ctx:
                    return
                if state.read_only and not read_only_action:
                    return self._send(403, {"error": "Blocked by Read-Only Inspector mode"})
                try:
                    result = handle_request(state.mcp_client, body)
                except KeyError as exc:
                    return self._send(404, {"error": str(exc)})
                except ValueError as exc:
                    return self._send(400, {"error": str(exc)})
                if not read_only_action:
                    state.telemetry.audit.append(f"designer.{(body.get('action') or 'write').lower()}",
                                                 actor=ctx["label"], outcome="ok")
                return self._send(200, result)

            if path == "/api/bus":
                action = (body.get("action") or "stats")
                read_only = is_bus_action_read_only(body)
                ctx = self._require(qs, "read" if read_only else "write")
                if not ctx:
                    return
                if state.read_only and not read_only:
                    return self._send(403, {"error": "Blocked by Read-Only Inspector mode"})
                try:
                    result = state.bus.handle(body)
                except KeyError as exc:
                    return self._send(404, {"error": str(exc)})
                except ValueError as exc:
                    return self._send(400, {"error": str(exc)})
                state.emit_agent_chat_event(body, result)
                state.telemetry.metrics.inc("bridge_bus_actions_total", 1, {"action": action})
                return self._send(200, result)

            if path == "/api/workflow":
                read_only_action = workflow_core.is_read_only(body)
                ctx = self._require(qs, "read" if read_only_action else "write")
                if not ctx:
                    return
                if state.read_only and not read_only_action:
                    return self._send(403, {"error": "Blocked by Read-Only Inspector mode"})
                action = (body.get("action") or "board").lower()
                try:
                    result = state.workflow_action(body)
                except KeyError as exc:
                    return self._send(404, {"error": str(exc)})
                except ValueError as exc:
                    return self._send(400, {"error": str(exc)})
                state.telemetry.metrics.inc("bridge_workflow_actions_total", 1, {"action": action})
                if not read_only_action:
                    state.telemetry.audit.append(f"workflow.{action}", actor=ctx["label"], outcome="ok")
                return self._send(200, result)

            if path == "/api/studios":
                action = (body.get("action") or "list").lower()
                ctx = self._require(qs, "read" if action in ("list", "status") else "write")
                if not ctx:
                    return
                try:
                    if action == "broadcast":
                        return self._send(200, state.broadcast(
                            kind=body.get("type") or body.get("kind") or "ping",
                            payload=body.get("payload") if body.get("payload") else {"path": body["path"]} if body.get("path") else None,
                            timeout=float(body.get("timeout") or 20.0),
                            dm=body.get("dm"),
                            tool=body.get("tool"),
                        ))
                    return self._send(200, state.fleet_action(body))
                except PermissionError as exc:
                    return self._send(403, {"error": str(exc)})
                except KeyError as exc:
                    return self._send(404, {"error": str(exc)})
                except ValueError as exc:
                    return self._send(400, {"error": str(exc)})

            if path == "/api/ops":
                action = (body.get("action") or "status").lower()
                required = "read" if action in ("status", "report") else "admin"
                ctx = self._require(qs, required)
                if not ctx:
                    return
                if action in ("status", "report"):
                    return self._send(200, state.ops_report())
                try:
                    result = state.direct_dispatch(action, body)
                except ValueError as exc:
                    return self._send(400, {"error": str(exc)})
                state.telemetry.audit.append(f"ops.{action}", actor=ctx["label"], outcome="ok")
                return self._send(200, result)

            if path == "/api/tunnel":
                action = (body.get("action") or "status").lower()
                required = "admin" if action in ("start", "stop", "restart") else "read"
                ctx = self._require(qs, required)
                if not ctx:
                    return
                try:
                    result = state.tunnel_action(body)
                except ValueError as exc:
                    return self._send(400, {"error": str(exc)})
                if action in ("start", "stop", "restart"):
                    state.telemetry.audit.append(f"tunnel.{action}", actor=ctx["label"], outcome="ok")
                    state.telemetry.events.emit("tunnel.action", {"action": action, "actor": ctx["label"]})
                return self._send(200, result)

            if path == "/api/tokens":
                ctx = self._require(qs, "admin")
                if not ctx:
                    return
                action = (body.get("action") or "list")
                try:
                    result = state.tokens.handle(body)
                except KeyError as exc:
                    return self._send(404, {"error": str(exc)})
                except ValueError as exc:
                    return self._send(400, {"error": str(exc)})
                if action in ("create", "revoke"):
                    state.telemetry.audit.append(
                        f"token.{action}", actor=ctx["label"],
                        target=result.get("id") or body.get("id") or "",
                        detail={"role": result.get("role")} if action == "create" else None,
                    )
                return self._send(200, result)

            if path == "/api/playtest/force-stop":
                if not self._require(qs, "write"):
                    return
                if (body or {}).get("action") == "evict_only":
                    return self._send(200, state.evict_playtest_peers(reason=(body or {}).get("reason") or "api_evict"))
                from mcp_core import manage_plugin_and_playtest_helper
                return self._send(200, manage_plugin_and_playtest_helper(state.mcp_client, {
                    "action": "force_stop_playtest",
                    "reason": (body or {}).get("reason") or "api_force_stop",
                }))

            if path == "/api/plugin-status":
                action = ((body or {}).get("action") or "status").lower()
                req_role = "read" if action in ("status", "version_matrix") else "write"
                if not self._require(qs, req_role):
                    return
                from mcp_core import manage_plugin_and_playtest_helper
                return self._send(200, manage_plugin_and_playtest_helper(state.mcp_client, body or {"action": "status"}))

            # Studio plugin posts completed job result
            if path == "/api/result":
                if not self._require(qs, "write"):
                    return
                if not state.complete_job(body):
                    return self._send(404, {"error": "no such job"})
                return self._send(200, {"ack": True})

            return self._send(404, {"error": "not found"})

        def _enforce_mcp_scope(self, rpc_in, ctx):
            """Block mutating MCP tool calls for read-scoped tokens (batch aware)."""
            if ctx.get("role") == "admin" or ctx.get("id") in ("open", "loopback"):
                return rpc_in, None

            def blocked(item):
                if not isinstance(item, dict) or item.get("method") != "tools/call":
                    return None
                params = item.get("params") or {}
                if not isinstance(params, dict):
                    return None  # Let the dispatcher report malformed requests.
                name = params.get("name")
                args = params.get("arguments") or {}
                if not isinstance(name, str) or not isinstance(args, dict):
                    return None
                spec = TOOL_MAP.get(name)
                if not spec:
                    return None
                if is_tool_call_read_only(name, args):
                    return None
                # Operator controls are admin-only on REST and remain so on MCP.
                if ctx.get("role") == "write" and name != "bridge_ops":
                    return None
                required = "admin" if name == "bridge_ops" else "write"
                message = (
                    f"Blocked by token scope: token '{ctx.get('label')}' has role "
                    f"'{ctx.get('role')}', which cannot call mutating tool '{name}'. "
                    f"Requires {required} scope."
                )
                return {
                    "jsonrpc": "2.0",
                    "id": item.get("id"),
                    "result": {
                        "isError": True,
                        "content": [{"type": "text", "text": message}],
                        "structuredContent": {"ok": False, "reason": "insufficient_scope", "tool": name},
                    },
                }

            if isinstance(rpc_in, list):
                for item in rpc_in:
                    err = blocked(item)
                    if err is not None:
                        return rpc_in, err
                return rpc_in, None
            err = blocked(rpc_in)
            if err is not None:
                return rpc_in, err
            return rpc_in, None

    return Handler


# ----------------------------------------------------------------------------
# Self-Contained Control Center & Next-Agent Handoff Hub (GET /)
# ----------------------------------------------------------------------------

STATIC_DIR = HERE / "static"

#: Cache the composed dashboard. The static files ship with the bridge and are
#: read once per process; `_static_mtime()` invalidates it in dev.
_DASHBOARD_CACHE: dict = {"key": None, "html": None}

#: CSP for every HTML document the bridge serves (v6.1.0, P0-S3). Scripts come
#: from `/static/` only, so there is no `'unsafe-inline'` for script: an escaped
#: attribute can no longer execute. Styles keep `'unsafe-inline'` because the
#: dashboard sets a handful of inline `style` properties at runtime.
DASHBOARD_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "connect-src 'self'; "
    "font-src 'self' data:; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)

#: Security headers sent with the dashboard and its static assets.
SECURITY_HEADERS = {
    "Content-Security-Policy": DASHBOARD_CSP,
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
}

def security_headers_for(state, is_html: bool = False, same_origin_frame: bool = False) -> dict:
    """Security headers for a response, allowing an embedded preview when asked.

    The v6.1.0 default is not framable at all (`frame-ancestors 'none'` plus
    `X-Frame-Options: DENY`), which is right for a developer tool and fatal for a
    hosted preview: the app is shown in an iframe on another origin, so the frame
    is refused and the operator sees a blank pane with no error. With
    `BRIDGE_FRAME_ANCESTORS` set, HTML documents are framable by *those* origins
    and nothing else; static assets keep the strict header.
    """
    headers = dict(SECURITY_HEADERS)
    if is_html and same_origin_frame and not getattr(state, "frame_ancestors", None) \
            and not getattr(state, "frame_wildcards", None):
        # The default for an embeddable document: our own documents may frame it,
        # nobody else. `'self'` in `frame-ancestors` means exactly that.
        headers["Content-Security-Policy"] = DASHBOARD_CSP.replace(
            "frame-ancestors 'none'", "frame-ancestors 'self'")
        headers["X-Frame-Options"] = "SAMEORIGIN"
        return headers
    allowed = list(getattr(state, "frame_ancestors", None) or [])
    allowed += list(getattr(state, "frame_wildcards", None) or [])
    if is_html and allowed:
        ancestors = " ".join(allowed)
        headers["Content-Security-Policy"] = (
            DASHBOARD_CSP.replace("frame-ancestors 'none'", f"frame-ancestors {ancestors}")
        )
        # Legacy header: one origin only, and `frame-ancestors` wins in modern
        # browsers, so a multi-origin list is expressed through CSP alone.
        # CSP `frame-ancestors` is authoritative in every current browser, and it
        # is what carries the real allowlist. The legacy header can only express
        # SAMEORIGIN or one origin, and an invalid value would simply be ignored,
        # so a wildcard or a list falls back to SAMEORIGIN (i.e. "no third-party
        # framing for a browser that cannot read the CSP").
        exact = len(allowed) == 1 and "*" not in allowed[0]
        headers["X-Frame-Options"] = allowed[0] if exact else "SAMEORIGIN"
    return headers


#: The only files `/static/` will serve. A whitelist, not a path join, so a
#: traversal in the URL cannot reach anything else on disk (v6.1.0, P0-S4).
STATIC_ASSETS = {
    "index.html": ("text/html; charset=utf-8", True),
    "dashboard.css": ("text/css; charset=utf-8", True),
    "dashboard.js": ("application/javascript; charset=utf-8", True),
    "designer.css": ("text/css; charset=utf-8", True),
    "designer.js": ("application/javascript; charset=utf-8", True),
    "workflow_canvas.js": ("application/javascript; charset=utf-8", True),
    "facility.js": ("application/javascript; charset=utf-8", True),
    "chat.html": ("text/html; charset=utf-8", True),
    "chat.css": ("text/css; charset=utf-8", True),
    "chat.js": ("application/javascript; charset=utf-8", True),
    "arena-dashboard-hero.png": ("image/png", False),
    "studio-plugin-mark.png": ("image/png", False),
}


def _static_mtime() -> tuple:
    try:
        return tuple(round(p.stat().st_mtime, 3) for p in sorted(STATIC_DIR.glob("*")))
    except OSError:
        return ()


def dashboard_html() -> str:
    """Compose `static/index.html` with content-addressed local assets.

    The dashboard lives in `roblox-bridge/static/`; composing its whitelisted
    references here keeps the strict script CSP and ensures image/CSS fixes land
    even when a browser has an older cached copy.
    """
    key = _static_mtime()
    if _DASHBOARD_CACHE["key"] == key and _DASHBOARD_CACHE["html"]:
        return _DASHBOARD_CACHE["html"]
    page = _substitute_asset_links(
        (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    )
    _DASHBOARD_CACHE["key"] = key
    _DASHBOARD_CACHE["html"] = page
    return page


_CHAT_CACHE: dict = {"key": None, "html": None}


def chat_html() -> str:
    """Compose the standalone Discord-style Agent Chat document (`GET /chat`)."""
    page = _substitute_asset_links((STATIC_DIR / "chat.html").read_text(encoding="utf-8"),
                                   cache=_CHAT_CACHE, cache_key="chat.html")
    return page


def _substitute_asset_links(page: str, cache: dict = None, cache_key: str = "") -> str:
    """Fill `__BRIDGE_VERSION__` and `v=__BRIDGE_ASSET_HASH__` in a served page.

    The hash is of the referenced file's own bytes, so editing `chat.js` changes
    the URL the page links and a browser cannot keep running yesterday's copy.
    """
    entry_key = None
    if cache is not None:
        try:
            entry_key = (cache_key,
                         round((STATIC_DIR / cache_key).stat().st_mtime, 3),
                         _asset_fingerprint("chat.js"),
                         _asset_fingerprint("chat.css"))
        except OSError:
            entry_key = None
        if entry_key is not None and cache.get("key") == entry_key and cache.get("html"):
            return cache["html"]
    page = page.replace("__BRIDGE_VERSION__", VERSION)

    def _substitute(match):
        # `group(1)` is the whole `/static/name?v=PLACEHOLDER` reference.
        ref = match.group(1)
        name = ref.split("?v=", 1)[0].rsplit("/", 1)[-1]
        return ref.replace("__BRIDGE_ASSET_HASH__", _asset_fingerprint(name) or VERSION)

    page = re.sub(r"(/[A-Za-z0-9_./-]+\?v=__BRIDGE_ASSET_HASH__)", _substitute, page)
    # Nothing should be left; if it is, the link was not a static asset.
    page = page.replace("__BRIDGE_ASSET_HASH__", VERSION)
    if cache is not None and entry_key is not None:
        cache["key"] = entry_key
        cache["html"] = page
    return page


def _asset_fingerprint(name: str) -> str:
    """Short content hash of a whitelisted static asset, or "" if unreadable."""
    if name not in STATIC_ASSETS:
        return ""
    try:
        return hashlib.sha256((STATIC_DIR / name).read_bytes()).hexdigest()[:12]
    except OSError:
        return ""


#: Documents the dashboard may embed in a same-origin iframe. Nothing else is
#: framable, and no cross-site page can frame any of them.
EMBEDDABLE_DOCUMENTS = ("/chat",)


def _is_document_path(path: str) -> bool:
    return path in EMBEDDABLE_DOCUMENTS


def _static_immutable(url_path: str) -> bool:
    """True when a `/static/...?v=<hash>` URL is content-addressed.

    `?v=` used to carry the release *number*, and the same release was served for
    a whole hour. A browser that had cached the previous `chat.js` kept running it
    after a fix — which looks exactly like "the fix did not work", with no way to
    tell from the server. The page now links a hash of the bytes, so a changed file
    is a changed URL and cannot be served from cache.
    """
    query = urlparse(url_path).query
    for part in query.split("&"):
        if part.startswith("v="):
            token = part[2:]
            return len(token) >= 8 and all(c in "0123456789abcdef" for c in token.lower())
    return False


def static_asset(name: str):
    """Return (body, content_type) for a whitelisted `/static/` file, else None."""
    entry = STATIC_ASSETS.get(name)
    if not entry:
        return None
    content_type, substitute = entry
    path = STATIC_DIR / name
    if content_type.startswith("image/"):
        try:
            return path.read_bytes(), content_type
        except OSError:
            return None
    try:
        body = path.read_text(encoding="utf-8")
    except OSError:
        return None
    if substitute:
        body = _substitute_asset_links(body)
    return body, content_type


# ----------------------------------------------------------------------------
# Server runner helpers (standalone CLI & embedded daemon thread)
# ----------------------------------------------------------------------------

TOKEN_FILE = HERE / "bridge.token"

#: Bind addresses that put the socket on an interface other than loopback.
PUBLIC_BIND_HOSTS = frozenset({"0.0.0.0", "::", "::0", "*", "all", ""})


def _bind_is_public(host: str) -> bool:
    """True when `host` would accept connections from somewhere other than this machine."""
    text = str(host or "").strip().lower()
    if text in PUBLIC_BIND_HOSTS:
        return True
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        # A hostname: anything that is not obviously loopback counts as exposed.
        return text not in ("localhost", "localhost.localdomain")
    return not addr.is_loopback


def probe_existing_bridge(host: str, port: int, timeout: float = 0.75):
    """Return the `/api/health` payload of a bridge already listening on this port.

    Two bridges on one port is not a supported configuration, and on Windows it
    used to happen silently: `SO_REUSEADDR` there is a *share* flag, so a second
    process binds 8077 and then both processes race for every connection. The
    operator sees an old bridge's state (for example "named tunnel connected, no
    hostname") while the new bridge's flags were correct all along. This probe
    turns that into one sentence before a socket is bound.
    """
    if not port:
        return None
    target = "127.0.0.1" if _bind_is_public(host) or str(host or "").startswith("::") else host
    url = f"http://{target}:{int(port)}/api/health"
    try:
        with urllib.request.urlopen(
            urllib.request.Request(url, headers={"Accept": "application/json"}),
            timeout=timeout,
        ) as response:
            payload = json.loads(response.read().decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001 - "nothing answered" is the normal case
        return None
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        return None
    if not isinstance(payload.get("version"), str) or "mcp_tools" not in payload:
        return None        # some other service on this port, not a bridge
    return payload


def mint_owner_token(path: Path = None, verbose: bool = True) -> str:
    """Create `bridge.token` at mode 0600 and return the new secret.

    v6.1.0 (P0-S5): a first run with no token used to come up in *open admin* —
    `authenticate()` hands role `admin` to id `open` whenever nothing is
    configured, and the default bind was `0.0.0.0`. Anyone on the LAN got the
    whole bridge. The token is now generated on first run instead.
    """
    target = Path(path) if path else TOKEN_FILE
    raw = "arb_" + secrets.token_urlsafe(30)
    target.parent.mkdir(parents=True, exist_ok=True)
    # Write through a temp file + replace so a crash cannot leave a half-written
    # credential, then tighten the mode (best effort on Windows).
    tmp = target.with_name(target.name + f".tmp-{os.getpid()}")
    tmp.write_text(raw + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, target)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    if verbose:
        print(f"[bridge] generated a new owner token and wrote it to {target} (mode 0600).", flush=True)
        print("[bridge] Studio plugin + CLI read it automatically; to print it: python3 setup.py --token", flush=True)
    return raw


def load_token_default(explicit_token: str = None, allow_generate: bool = True,
                       verbose: bool = True) -> str:
    """Resolve the owner credential: explicit → `BRIDGE_TOKEN` → `bridge.token`.

    With `allow_generate` (the default for the standalone CLI) a first run with
    no credential anywhere mints one instead of coming up in open-admin mode.
    Embedded callers (`setup.py`, tests) pass `allow_generate=False` and decide
    for themselves.
    """
    if explicit_token is not None and explicit_token != "":
        candidate = explicit_token.strip()
        if candidate == PLACEHOLDER_TOKEN:
            raise ValueError(
                f"refusing to start with the demo placeholder token '{PLACEHOLDER_TOKEN}'. "
                "Run `python3 setup.py --rotate` to mint a real one."
            )
        return candidate
    env_tok = os.environ.get("BRIDGE_TOKEN")
    if env_tok and env_tok.strip():
        if env_tok.strip() == PLACEHOLDER_TOKEN:
            raise ValueError(
                f"BRIDGE_TOKEN is set to the demo placeholder '{PLACEHOLDER_TOKEN}'; pick a real secret."
            )
        return env_tok.strip()
    if TOKEN_FILE.is_file():
        txt = TOKEN_FILE.read_text(encoding="utf-8").strip()
        if txt and txt != PLACEHOLDER_TOKEN:
            return txt
    if allow_generate:
        return mint_owner_token(verbose=verbose)
    return ""


#: Concurrent in-flight requests before a new connection is refused with 503.
#: `ThreadingHTTPServer` spawns a thread per connection with no ceiling, so a
#: burst (or a hostile page holding many slow streams) grew memory and thread
#: count without bound. SSE streams count against this, which is why the default
#: is generous rather than tiny — one operator's dashboard holds a handful.
DEFAULT_MAX_CONCURRENT_REQUESTS = 64


class BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """`ThreadingHTTPServer` with a ceiling on in-flight requests (P1-B5).

    Saturation is refused immediately with `503` + `Retry-After` rather than
    queued, so an overloaded bridge stays responsive for the connections it
    already accepted instead of hanging on accept().
    """

    daemon_threads = True

    #: On Windows `SO_REUSEADDR` is a *share* flag: it lets a second process bind a
    #: port that is already listening, and then both processes race for every
    #: connection. That silently produced the "my named tunnel has no hostname"
    #: report while the process answering was an older bridge. Ask for an
    #: exclusive listener there instead; Unix keeps `SO_REUSEADDR` so a quick
    #: restart is not blocked by TIME_WAIT.
    allow_reuse_address = os.name != "nt"

    def __init__(self, *args, max_concurrent: int = None, **kwargs):
        super().__init__(*args, **kwargs)
        raw = (max_concurrent if max_concurrent is not None
               else os.environ.get("BRIDGE_MAX_CONCURRENT_REQUESTS"))
        try:
            self.max_concurrent = max(4, int(raw or DEFAULT_MAX_CONCURRENT_REQUESTS))
        except (TypeError, ValueError):
            self.max_concurrent = DEFAULT_MAX_CONCURRENT_REQUESTS
        self._inflight = threading.Semaphore(self.max_concurrent)
        self.rejected_connections = 0
        self._last_saturation_event = 0.0

    def server_bind(self):
        """Bind exclusively on Windows, and name the server by address everywhere.

        `http.server.HTTPServer.server_bind` fills `server_name` with
        `socket.getfqdn(host)` — a reverse DNS lookup of the bind address
        that runs *before* `listen()`, so on hosts where that lookup stalls
        (measured at 35 s on some macOS/VM resolvers) the bridge socket is
        bound but answers nothing for the whole stall: readiness probes
        time out against a perfectly healthy tree. Nothing in the bridge
        reads the FQDN — the handler uses the numeric `server_port` — so
        keep the bound tuple and skip the lookup entirely.

        Windows needs one extra step: `SO_EXCLUSIVEADDRUSE` is the flag that
        makes a second bind on the same port fail (see `allow_reuse_address`),
        and it has to be set before `bind()`.
        """
        if os.name == "nt":
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except (AttributeError, OSError):
                pass
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = port

    # Companion IPv6-loopback listener (Dec 2026 localhost fix): created by
    # create_http_server when bound to IPv4 loopback, stored on the primary
    # so lifecycle calls here tear it down too. Its own attribute is never
    # set, so these overrides do not recurse when it shuts down itself.
    def shutdown(self):
        super().shutdown()
        v6 = getattr(self, "bridge_ipv6_server", None)
        if v6 is not None:
            v6.shutdown()
            v6.server_close()

    def server_close(self):
        super().server_close()
        v6 = getattr(self, "bridge_ipv6_server", None)
        if v6 is not None:
            try:
                v6.shutdown()
            except OSError:
                pass
            v6.server_close()

    def process_request(self, request, client_address):
        if not self._inflight.acquire(blocking=False):
            self.rejected_connections += 1
            self._report_saturation()
            self._send_busy(request)
            try:
                self.shutdown_request(request)
            except OSError:
                pass
            return
        # Started by hand rather than via super() so a ThreadError cannot leak a
        # semaphore permit (the base class swallows that case and returns).
        started = False
        try:
            worker = threading.Thread(
                target=self.process_request_thread,
                args=(request, client_address),
                name=f"bridge-http-{client_address[0]}",
            )
            worker.daemon = self.daemon_threads
            worker.start()
            started = True
        except (threading.ThreadError, OSError):
            self.handle_error(request, client_address)
            try:
                self.shutdown_request(request)
            except OSError:
                pass
        finally:
            if not started:
                self._inflight.release()

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._inflight.release()

    def handle_error(self, request, client_address):
        """Swallow client-disconnect tracebacks; report everything else.

        socketserver's default prints a full traceback per aborted
        connection. A browser giving up on a long-running request
        (the self-test takes minutes) is routine operator behaviour,
        not a bridge fault — on Windows it arrives as
        ConnectionAbortedError/WSAECONNABORTED (10053), on Unix as
        ECONNRESET/EPIPE. Real handler bugs still go to stderr.
        """
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionAbortedError,
                           ConnectionResetError, ConnectionRefusedError)):
            return
        if isinstance(exc, OSError) and exc.errno in (32, 104, 10052, 10053, 10054, 10055):
            return
        super().handle_error(request, client_address)

    def _send_busy(self, request):
        body = json.dumps({
            "error": (f"bridge is at its concurrent-request limit "
                      f"({self.max_concurrent} in flight); retry shortly"),
            "retryAfter": 1,
        }).encode("utf-8")
        try:
            request.sendall(
                b"HTTP/1.1 503 Service Unavailable\r\n"
                b"Content-Type: application/json\r\n"
                b"Retry-After: 1\r\n"
                b"Connection: close\r\n"
                b"Content-Length: " + str(len(body)).encode("ascii") + b"\r\n\r\n" + body)
        except OSError:
            pass

    def _report_saturation(self):
        """One event per second at most: saturation is worth seeing, and a flood
        of it is exactly when the event stream must not be the thing that dies."""
        state = getattr(self, "bridge_state", None)
        if state is None:
            return
        now = time.time()
        if now - self._last_saturation_event < 1.0:
            return
        self._last_saturation_event = now
        try:
            state.telemetry.events.emit("http.saturated", {
                "limit": self.max_concurrent,
                "rejectedTotal": self.rejected_connections,
            }, level="warn")
            state.telemetry.metrics.inc("bridge_http_rejected_total", 1)
        except Exception:  # noqa: BLE001 - telemetry must never break serving
            pass


class _LoopbackV6Server(BoundedThreadingHTTPServer):
    """IPv6-loopback companion listener (Dec 2026 localhost fix).

    Same handler and BridgeState as the primary IPv4 server; exists only so
    a client that resolves `localhost` to ::1 first still reaches the
    bridge. Studio 0.751+ refuses HttpService to literal IPs, so the plugin
    polls the name `localhost`, whose resolution order is the client's
    choice. Bound best-effort by create_http_server; the primary's
    shutdown/server_close tear this one down.
    """

    address_family = socket.AF_INET6
    daemon_threads = True


#: How long a restart may wait for the previous listener to release its port.
BIND_RETRY_SECONDS = 6.0


def _bind_with_grace(host, port, state, max_concurrent_requests):
    """Bind the listener, tolerating the port's previous owner for a few seconds.

    `BoundedThreadingHTTPServer` sets `SO_EXCLUSIVEADDRUSE` on Windows instead of
    `SO_REUSEADDR` (see `allow_reuse_address`), so a port whose last listener left
    connections in `TIME_WAIT` can refuse a bind for a moment. That is exactly the
    Ctrl+C-then-restart rhythm, and failing on it would be a worse trade than the
    hazard the exclusive flag removes. A *live* bridge is different: it answers
    `/api/health`, so the wait is skipped and the error surfaces immediately.
    """
    deadline = time.monotonic() + BIND_RETRY_SECONDS
    while True:
        try:
            return BoundedThreadingHTTPServer((host, port), make_http_handler(state),
                                              max_concurrent=max_concurrent_requests)
        except OSError as exc:
            busy = getattr(exc, "errno", None) == errno.EADDRINUSE or (
                os.name == "nt" and getattr(exc, "winerror", None) == 10048)
            if not busy or probe_existing_bridge(host, port):
                raise
            if time.monotonic() >= deadline:
                raise OSError(
                    errno.EADDRINUSE,
                    f"{host}:{port} is still held by something that is not an Arena bridge; "
                    "stop it or choose another --port",
                ) from exc
            time.sleep(0.5)


def create_http_server(
    host: str = "127.0.0.1",
    port: int = 8077,
    token: str = None,
    read_only: bool = False,
    compact: bool = None,
    defer_tools: bool = None,
    toolsets=None,
    guard_place_id: int = None,
    state_dir: str = None,
    auto_tunnel: bool = False,
    tunnel_flavor: str = "auto",
    tunnel_protocol: str = "auto",
    tunnel_token: str = None,
    tunnel_name: str = None,
    public_url: str = None,
    tunnel_binary: str = None,
    sweep_interval: float = 300.0,
    sweep_offline_seconds: float = 900.0,
    require_confirm: str = "off",
    confirm_ttl_seconds: float = 180.0,
    confirm_allowance_seconds: float = 600.0,
    confirm_wait_seconds: float = 45.0,
    auto_task_ms: float = None,
    allowed_origins=None,
    max_body_bytes: int = None,
    max_concurrent_requests: int = None,
    no_auth: bool = False,
    generate_token: bool = False,
    trust_proxy_host: bool = None,
    frame_ancestors=None,
):
    """Build the HTTP server + `BridgeState`.

    `host` defaults to loopback: binding `0.0.0.0` used to be the default, which
    combined with a missing `bridge.token` produced an open admin bridge on the
    LAN (v6.1.0, P0-S5). `no_auth=True` is the only way to get the old
    credential-free behaviour, and it is announced loudly.
    """
    resolved_token = "" if no_auth else load_token_default(token, allow_generate=generate_token)
    if _bind_is_public(host):
        print(
            f"[bridge] WARNING: exposed on all interfaces ({host}:{port}). "
            "Anyone who can route to this machine can reach the bridge. "
            "Prefer --host 127.0.0.1 plus --tunnel (authenticated, TLS, revocable).",
            flush=True,
        )
    if no_auth or not resolved_token:
        print(
            "[bridge] WARNING: running WITHOUT authentication — every route is open admin. "
            "This is only safe behind a trusted reverse proxy or for a throwaway test.",
            flush=True,
        )
    state = BridgeState(
        token=resolved_token,
        read_only=read_only,
        compact=compact,
        defer_tools=defer_tools,
        toolsets=toolsets,
        guard_place_id=guard_place_id,
        state_dir=state_dir,
        auto_tunnel=False,  # started after the socket is bound, so the port is known
        tunnel_flavor=tunnel_flavor,
        tunnel_protocol=tunnel_protocol,
        tunnel_token=tunnel_token,
        tunnel_name=tunnel_name,
        public_url=public_url,
        tunnel_binary=tunnel_binary,
        sweep_interval=sweep_interval,
        sweep_offline_seconds=sweep_offline_seconds,
        require_confirm=require_confirm,
        confirm_ttl_seconds=confirm_ttl_seconds,
        confirm_allowance_seconds=confirm_allowance_seconds,
        confirm_wait_seconds=confirm_wait_seconds,
        auto_task_ms=auto_task_ms,
        allowed_origins=allowed_origins,
        max_body_bytes=max_body_bytes,
    )
    if trust_proxy_host is not None:
        state.trust_proxy_host = bool(trust_proxy_host)
    if frame_ancestors is not None:
        if isinstance(frame_ancestors, str):
            frame_ancestors = [o.strip() for o in frame_ancestors.split(",") if o.strip()]
        state.frame_ancestors = [str(o).strip().rstrip("/") for o in frame_ancestors if str(o).strip()]
    httpd = _bind_with_grace(host, port, state, max_concurrent_requests)
    httpd.daemon_threads = True
    # Set before serving: `_report_saturation` reads it off the server instance.
    httpd.bridge_state = state
    bound_port = httpd.server_address[1]
    if host in ("127.0.0.1", "localhost"):
        try:
            v6_httpd = _LoopbackV6Server(("::1", int(httpd.server_address[1]), 0, 0),
                                         make_http_handler(state),
                                         max_concurrent=max_concurrent_requests)
            v6_httpd.daemon_threads = True
            v6_httpd.bridge_state = state
            httpd.bridge_ipv6_server = v6_httpd
            threading.Thread(target=v6_httpd.serve_forever,
                             kwargs={"poll_interval": 0.5}, daemon=True,
                             name="arena-bridge-ipv6-loopback").start()
        except OSError as exc:
            print(f"[bridge] IPv6 loopback listener unavailable ({exc}); localhost clients will use IPv4.", flush=True)
    state.bind_host = host
    state.bind_port = int(bound_port)
    state.tunnel.port = int(bound_port)
    state.tunnel.local_url = f"http://127.0.0.1:{bound_port}"
    if auto_tunnel:
        state.tunnel_action({"action": "start"})
    return httpd, state


def _run_without_credential(args) -> bool:
    """True when the configured bridge must run with no credential at all.

    Precedence, in order:

    * `--no-auth` / `--no-generate-token` / `BRIDGE_NO_AUTH=1` — explicit opt-out.
    * A credential the caller actually supplied: `--token`, `BRIDGE_TOKEN`, or an
      existing `bridge.token`. Supplying one is itself the decision to use it, and
      dropping it broke `setup.py --tunnel` (the tunnel then refused to publish,
      because publishing an unauthenticated bridge is forbidden).
    * `--auth` / `BRIDGE_AUTH=1` — opt-in with nothing supplied: mint `bridge.token`
      on first run rather than refusing to start.
    * Otherwise open, local-only.
    """
    if bool(getattr(args, "no_auth", False)) or bool(getattr(args, "no_generate_token", False)):
        return True
    if (getattr(args, "token", None) or "").strip():
        return False
    if os.environ.get("BRIDGE_TOKEN", "").strip():
        return False
    try:
        if TOKEN_FILE.is_file() and TOKEN_FILE.read_text(encoding="utf-8").strip():
            return False
    except OSError:
        pass
    return not bool(getattr(args, "auth", False))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=int(os.environ.get("BRIDGE_PORT", 8077)))
    ap.add_argument("--host", default=os.environ.get("BRIDGE_HOST", "127.0.0.1"),
                    help="Bind address. Defaults to loopback; pass 0.0.0.0 (or set BRIDGE_HOST) "
                         "to expose on every interface — that prints a warning, and you should "
                         "prefer --tunnel instead.")
    ap.add_argument("--token", default=None, help="Shared secret (auto-reads bridge.token if present)")
    ap.add_argument("--auth", action="store_true",
                    default=os.environ.get("BRIDGE_AUTH", "") in ("1", "true", "yes", "on"),
                    help="Require a token for the console and the API. OFF by default so the "
                         "operator is never locked out of their own bridge; when on, the token "
                         "comes from --token, BRIDGE_TOKEN, or bridge.token.")
    ap.add_argument("--no-auth", action="store_true",
                    default=os.environ.get("BRIDGE_NO_AUTH", "") in ("1", "true", "yes"),
                    help="Explicitly run without a credential (the default; kept so existing "
                         "scripts and docs keep working).")
    ap.add_argument("--trust-proxy-host", action="store_true",
                    default=os.environ.get("BRIDGE_TRUST_PROXY_HOST", "") in ("1", "true", "yes", "on"),
                    help="Accept a browser Origin that differs from this Host (codespaces/E2B/ngrok preview "
                         "proxies) when the request already carries a valid token. Needed when a preview URL "
                         "is not in BRIDGE_ALLOWED_ORIGINS and the proxy rewrites Host.")
    ap.add_argument("--preview", nargs="?", const="https://*.e2b.app", default=None,
                    metavar="ORIGINS",
                    help="Run for a hosted preview: allow the preview's origin to frame the "
                         "console and accept its rewritten Host. Shortcut for "
                         "--frame-ancestors + --trust-proxy-host. Default ORIGINS: "
                         "https://*.e2b.app; pass a comma-separated list to narrow it. "
                         "Also accepted as BRIDGE_PREVIEW=1.")
    ap.add_argument("--frame-ancestors", default=os.environ.get("BRIDGE_FRAME_ANCESTORS", ""),
                    help="Comma-separated origins allowed to embed the console in an iframe "
                         "(hosted previews). Default: none — frame-ancestors 'none'. "
                         "Example: --frame-ancestors https://8077-abc.e2b.app")
    ap.add_argument("--no-generate-token", action="store_true",
                    help="Do not auto-create bridge.token on first run; start unauthenticated "
                         "(same effect as the default and as --no-auth) and say so.")
    ap.add_argument(
        "--read-only",
        action="store_true",
        default=os.environ.get("BRIDGE_READ_ONLY", "") in ("1", "true", "yes"),
        help="Run in Read-Only Inspector mode (blocks all mutating jobs & MCP tools)",
    )
    ap.add_argument(
        "--place-id",
        type=int,
        default=int(os.environ["BRIDGE_PLACE_ID"]) if os.environ.get("BRIDGE_PLACE_ID") else None,
        help="Optional PlaceId write guard",
    )
    ap.add_argument("--tunnel", action="store_true",
                    help="Supervise a public cloudflared/ngrok tunnel for this bridge (auto-restart, health probes)")
    ap.add_argument("--tunnel-flavor", default=os.environ.get("BRIDGE_TUNNEL_FLAVOR", "auto"),
                    choices=["auto", "cloudflared", "ngrok"], help="Tunnel provider")
    ap.add_argument("--tunnel-protocol", default=os.environ.get("BRIDGE_TUNNEL_PROTOCOL", "auto"),
                    choices=["auto", "http2", "quic"],
                    help="Cloudflare tunnel edge transport (use http2 behind UDP-blocking firewalls; auto falls back to http2)")
    ap.add_argument("--tunnel-token", default=os.environ.get("TUNNEL_TOKEN"),
                    help="Cloudflare named-tunnel token (https://one.dash.cloudflare.com)")
    ap.add_argument("--tunnel-name", default=os.environ.get("BRIDGE_TUNNEL_NAME"),
                    help="Optional hostname label for a named tunnel")
    ap.add_argument("--public-url", default=os.environ.get("BRIDGE_PUBLIC_URL"),
                    help="Report a tunnel URL you run yourself (disables supervision)")
    ap.add_argument("--sweep-interval", type=float,
                    default=float(os.environ.get("BRIDGE_SWEEP_INTERVAL", "300")),
                    help="Seconds between automatic stale-agent sweeps (0 disables)")
    ap.add_argument("--sweep-offline", type=float,
                    default=float(os.environ.get("BRIDGE_SWEEP_OFFLINE", "900")),
                    help="An agent must be silent this long before its tasks are released")
    ap.add_argument("--require-confirm",
                    default=os.environ.get("BRIDGE_REQUIRE_CONFIRM", "off"),
                    help="Human-in-the-loop gate for dangerous MCP tool calls: off | destructive | write | all "
                         "(destructive also accepts 1/true). Modern clients get an input_required round-trip, "
                         "everyone else waits for an operator answer on /api/confirmations.")
    ap.add_argument("--confirm-ttl", type=float,
                    default=float(os.environ.get("BRIDGE_CONFIRM_TTL") or 180),
                    help="Seconds an unanswered confirmation stays answerable (default 180, max 900)")
    ap.add_argument("--confirm-allowance", type=float,
                    default=float(os.environ.get("BRIDGE_CONFIRM_ALLOWANCE") or 600),
                    help="Seconds a 'remember this' approval lasts for the same tool (default 600, 0 disables)")
    ap.add_argument("--confirm-wait", type=float,
                    default=float(os.environ.get("BRIDGE_CONFIRM_WAIT_SECONDS") or 45),
                    help="How long a legacy-era (pre-2026-07-28) call blocks waiting for an operator "
                         "before it fails with confirmation_timeout (default 45, max 300)")
    ap.add_argument("--auto-task-ms", type=float,
                    default=(float(os.environ["BRIDGE_MCP_AUTO_TASK_MS"])
                             if os.environ.get("BRIDGE_MCP_AUTO_TASK_MS") else 0.0),
                    help="Promote a tool call to an MCP task handle when it runs longer than this many "
                         "milliseconds (0 = never; needs the client to declare the tasks extension)")
    ap.add_argument("--compact", action="store_true",
                    default=os.environ.get("BRIDGE_COMPACT", "").strip().lower() in ("1", "true", "yes", "on"),
                    help="Compact tool-result text (shorter trees/source/results; structuredContent stays complete)")
    ap.add_argument("--defer-tools", action="store_true",
                    default=os.environ.get("BRIDGE_DEFER_TOOLS", "").strip().lower() in ("1", "true", "yes", "on"),
                    help="Advertise only the core tools until search_tools reveals specialized ones (hidden tools stay callable by name)")
    ap.add_argument("--toolsets", default=os.environ.get("BRIDGE_TOOLSETS", ""),
                    help="Comma-separated tool presets to advertise (core, studio, build, qa, media, ops, web); empty = all tools")
    ap.add_argument("--preset", choices=["safe", "balanced", "full"],
                    default=os.environ.get("BRIDGE_PRESET") or None,
                    help="Launch preset: safe (Inspector + gate all), balanced (token + gate destructive), full (gate off). Explicit --read-only/--require-confirm win.")
    ap.add_argument("--state-dir", default=os.environ.get("BRIDGE_STATE_DIR"),
                    help="Directory for bus/token/audit/tunnel state (default: roblox-bridge/bridge_state)")
    ap.add_argument("--web", choices=["off", "read", "write"], default=None,
                    help="Web tools for agents: off, read (GET/HEAD + search, the default) or write "
                         "(adds POST/PUT/PATCH/DELETE and web_download)")
    ap.add_argument("--web-allow-host", action="append", default=None, metavar="HOST",
                    help="Restrict agent web egress to these hosts (repeatable; suffix match, e.g. roblox.com)")
    ap.add_argument("--web-deny-host", action="append", default=None, metavar="HOST",
                    help="Refuse these hosts even if allowed (repeatable)")
    ap.add_argument("--web-max-bytes", type=int, default=None,
                    help="Per-response body cap for web tools (default 2 MiB, hard cap 8 MiB)")
    args = ap.parse_args()
    if args.preview is None and os.environ.get("BRIDGE_PREVIEW", "") in ("1", "true", "yes", "on"):
        args.preview = os.environ.get("BRIDGE_FRAME_PATTERNS") or "https://*.e2b.app"
    if args.preview is not None:
        args.frame_ancestors = args.preview
        args.trust_proxy_host = True

    # The web policy is resolved from the environment by `webtools.load_policy` on
    # every call, so the flags are applied here instead of being threaded through
    # BridgeState: the stdio server, the HTTP server and a test all read the same
    # four variables, and `/api/policy` reports what that resolution produced.
    if args.web:
        os.environ["BRIDGE_WEB"] = args.web
    if args.web_allow_host:
        os.environ["BRIDGE_WEB_ALLOW_HOSTS"] = ",".join(args.web_allow_host)
    if args.web_deny_host:
        os.environ["BRIDGE_WEB_DENY_HOSTS"] = ",".join(args.web_deny_host)
    if args.web_max_bytes:
        os.environ["BRIDGE_WEB_MAX_BYTES"] = str(args.web_max_bytes)

    # One bridge per port. Starting a second one does not "just fail": on Windows
    # both binds succeed (`SO_REUSEADDR` is a share flag there) and the two
    # processes race for every request, so the operator debugs the wrong bridge.
    # Refuse before a socket exists.
    existing = probe_existing_bridge(args.host, args.port)
    if existing:
        print(
            f"[bridge] port {args.port} is already served by Arena bridge "
            f"v{existing.get('version') or 'unknown'}. Refusing to start a second bridge on "
            "one port: requests would be split between two processes (on Windows both binds "
            "succeed silently), and the flags you just passed would not be the ones answering.",
            flush=True,
        )
        print(
            f"[bridge] Stop the running bridge (Ctrl+C in that window) and retry, or use a "
            f"different port: --port {int(args.port) + 1}",
            flush=True,
        )
        raise SystemExit(2)

    effective_read_only, effective_require_confirm = args.read_only, args.require_confirm
    if args.preset:
        effective_read_only, effective_require_confirm = resolve_launch_preset(
            args.preset,
            read_only=True if "--read-only" in sys.argv else None,
            require_confirm=args.require_confirm if "--require-confirm" in sys.argv else None,
        )
    srv, state = create_http_server(
        host=args.host,
        port=args.port,
        token=args.token,
        read_only=effective_read_only,
        guard_place_id=args.place_id,
        state_dir=args.state_dir,
        auto_tunnel=args.tunnel,
        tunnel_flavor=args.tunnel_flavor,
        tunnel_protocol=args.tunnel_protocol,
        tunnel_token=args.tunnel_token,
        tunnel_name=args.tunnel_name,
        public_url=args.public_url,
        sweep_interval=args.sweep_interval,
        sweep_offline_seconds=args.sweep_offline,
        require_confirm=effective_require_confirm,
        confirm_ttl_seconds=args.confirm_ttl,
        confirm_allowance_seconds=args.confirm_allowance,
        confirm_wait_seconds=args.confirm_wait,
        auto_task_ms=args.auto_task_ms,
        compact=args.compact,
        defer_tools=args.defer_tools,
        toolsets=args.toolsets or None,
        # v7.0.2 made authentication opt-in, but `not bool(args.auth)` alone meant
        # that a credential the caller *explicitly supplied* was thrown away:
        # `--token X` (and `setup.py --tunnel`, which always passes one) still
        # started an open bridge. The tunnel gate then refused to publish
        # (tunnel_action: "refusing to expose the bridge publicly without a
        # token"), and `setup.py --tunnel` printed no cloudflare URL at all.
        # Supplying a credential IS opting in; `--no-auth` is still the explicit
        # way out; and with no credential and no `--auth` the bridge stays open
        # local-only, as v7.0.2 intended.
        no_auth=_run_without_credential(args),
        generate_token=not args.no_generate_token,
        trust_proxy_host=args.trust_proxy_host,
        frame_ancestors=args.frame_ancestors,
    )
    ro_str = " [READ-ONLY INSPECTOR]" if state.read_only else ""
    compact_str = " [COMPACT]" if getattr(state, "compact", False) else ""
    defer_str = " [DEFER-TOOLS]" if getattr(state, "defer_tools", False) else ""
    toolsets_str = (" [TOOLSETS:" + ",".join(getattr(state, "toolset_presets", ()) or ()) + "]"
                    if getattr(state, "toolset_presets", ()) else "")
    bound_port = srv.server_address[1]
    if not state.token:
        # v6.1.0 (P0-S5): open mode is an explicit choice now, so it is recorded
        # in the audit chain, not just printed once at startup.
        try:
            state.telemetry.audit.append(
                "bridge.open_auth", actor="server", target=f"{args.host}:{bound_port}",
                detail={"reason": "--no-auth" if args.no_auth else "--no-generate-token",
                        "publicBind": _bind_is_public(args.host)},
                outcome="warn",
            )
            state.publish_mcp_event("bridge.open_auth",
                                    {"host": args.host, "port": bound_port}, level="warn")
        except Exception:  # noqa: BLE001 - telemetry must never stop startup
            pass
    print(
        f"[bridge] v{VERSION}{ro_str}{compact_str}{defer_str}{toolsets_str} listening on {args.host}:{bound_port} "
        f"(token {'set' if state.token else 'DISABLED (open admin)'}, "
        f"Control Center http://127.0.0.1:{bound_port}/, "
        f"MCP http://127.0.0.1:{bound_port}/mcp, ops http://127.0.0.1:{bound_port}/#ops)",
        flush=True,
    )
    if args.tunnel:
        print("[bridge] tunnel supervisor starting (cloudflared/ngrok)…", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            state._reaper_stop.set()
            state.tunnel.stop()
        finally:
            srv.shutdown()


if __name__ == "__main__":
    main()
