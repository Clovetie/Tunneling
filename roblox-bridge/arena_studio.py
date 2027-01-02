#!/usr/bin/env python3
"""
arena_studio.py — Full-featured CLI for the Arena <-> Roblox Studio MCP Bridge (v8.6.5).

Supports every MCP tool and bridge operation from your terminal or HANDS MODE (`ab.ps1`),
with strict UTF-8 handling on Windows, macOS, and Linux.

Core commands:
    python3 arena_studio.py health | doctor [--probe-studio] [--inspect-installed-plugin] | peers | state | ping | watch
    python3 arena_studio.py survey [--out survey.json]
    python3 arena_studio.py inspect [Workspace] [--depth 2] [--summary]
    python3 arena_studio.py search [query] [--root game] [--is-a BasePart] [--tag Spot]
    python3 arena_studio.py read ServerScriptService.GameSystems.Config [--start 1 --end 50]
    python3 arena_studio.py script ServerScriptService.GameSystems Config Config.lua --class ModuleScript --replace
    python3 arena_studio.py edit ServerScriptService.GameSystems.Config --old "ShowPhase = true" --new "ShowPhase = false" --replace
    python3 arena_studio.py grep "TurnSpeed" [--root ServerScriptService]
    python3 arena_studio.py require-fresh ServerScriptService.GameSystems.Config --code "return MODULE.Hud"
    python3 arena_studio.py check ../roblox-kit/modules
    python3 arena_studio.py drift ../roblox-kit/modules ServerScriptService.GameSystems
    python3 arena_studio.py sync  ../roblox-kit/modules ServerScriptService.GameSystems
    python3 arena_studio.py run "return {place = game.Name}" [--dm edit|server|client]
    python3 arena_studio.py runfile ../jobs/baseline_survey.lua

v5 ops & multi-agent commands:
    python3 arena_studio.py ops [--json]
    python3 arena_studio.py metrics [--prometheus]
    python3 arena_studio.py audit [--verify] [--limit 20]
    python3 arena_studio.py confirmations [--json]
    python3 arena_studio.py approve cfm-91ab3f0c2d11 [--remember] [--note "pair-tested"]
    python3 arena_studio.py deny cfm-91ab3f0c2d11 --note "wrong place"
    python3 arena_studio.py subscriptions [--close sub-7c2f]
    python3 arena_studio.py tunnel status|probe|history|start|stop|restart [--protocol auto|http2|quic]
    python3 arena_studio.py tokens list|create --label ci --role write --ttl 86400|revoke --id tok-123
    python3 arena_studio.py bus register --name "Gemini 4 Argon" --role partner
    python3 arena_studio.py bus agents|tasks|feed|export
    python3 arena_studio.py bus post --agent agent-xxxx --subject "handoff" --body "take the UI pass" --to agent-yyyy
    python3 arena_studio.py bus task-create --title "Polish shop UI" --priority high --agent agent-xxxx
    python3 arena_studio.py bus task-claim --task task-xxxx --agent agent-xxxx
    python3 arena_studio.py bus task-complete --task task-xxxx --agent agent-xxxx --result "shipped"
"""

import argparse
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from auth_core import PLACEHOLDER_TOKEN, token_fingerprint
from mcp_core import BridgeClient, TOOL_SPECS, execute_tool, run_luau_check

# Ensure Windows consoles never corrupt UTF-8 output with cp1252
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _diagnostic_timeout(value: str) -> float:
    try:
        seconds = float(value)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError("timeout must be a number between 1 and 30 seconds") from exc
    if not math.isfinite(seconds) or not 1 <= seconds <= 30:
        raise argparse.ArgumentTypeError("timeout must be a finite number between 1 and 30 seconds")
    return seconds


def _resolve_token() -> str:
    env_tok = os.environ.get("BRIDGE_TOKEN", "").strip()
    if env_tok:
        return env_tok
    local_tok = Path(__file__).resolve().parent / "bridge.token"
    if local_tok.is_file():
        txt = local_tok.read_text(encoding="utf-8").strip()
        if txt:
            return txt
    # Last resort: the demo literal. `TokenStore.authenticate` refuses it
    # (v6.1.0, P0-S5), so a CLI pointed at a real bridge with no credential
    # gets a clean 401 instead of silently working with a shared secret.
    return PLACEHOLDER_TOKEN


BASE = os.environ.get("BRIDGE_URL", "http://127.0.0.1:8077").rstrip("/")
TOKEN = _resolve_token()


def call(method: str, path: str, payload=None, timeout: float = 140.0):
    url = f"{BASE}{path}"
    headers = {}
    if TOKEN:
        # v6.1.0 (P0-S2): header-only. A credential in a query string leaks into
        # proxy logs, browser history and Referer. The bridge stopped accepting
        # `?token=` outside the SSE stream, so appending it is now dead weight.
        headers["X-Arena-Token"] = TOKEN
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        return {"error": f"HTTP {exc.code}", "body": exc.read().decode("utf-8", "replace")[:400]}
    except urllib.error.URLError as exc:
        return {"error": f"cannot reach bridge at {BASE} ({exc.reason}). Is server.py running?"}


def call_text(method: str, path: str, payload=None, timeout: float = 60.0) -> str:
    """Raw-text response helper (Prometheus exposition, SSE snapshots, markdown)."""
    url = f"{BASE}{path}"
    headers = {}
    if TOKEN:
        # v6.1.0 (P0-S2): header-only. A credential in a query string leaks into
        # proxy logs, browser history and Referer. The bridge stopped accepting
        # `?token=` outside the SSE stream, so appending it is now dead weight.
        headers["X-Arena-Token"] = TOKEN
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return f"HTTP {exc.code}: " + exc.read().decode("utf-8", "replace")[:400]
    except urllib.error.URLError as exc:
        return f"cannot reach bridge at {BASE} ({exc.reason}). Is server.py running?"


def submit(kind: str, payload: dict, note: str = None, wait: float = 60.0, dm: str = "auto", peer_id: str = None):
    body = {"type": kind, "payload": payload, "note": note, "wait": wait}
    if dm and dm != "auto":
        body["dm"] = dm
    if peer_id:
        body["peer_id"] = peer_id
    return call("POST", "/api/jobs", body, timeout=max(wait + 20.0, 35.0))


def show(job: dict, full: bool = False, raw_json: bool = False) -> int:
    if raw_json:
        print(json.dumps(job, indent=2, ensure_ascii=False))
        return 0 if job.get("status") in (None, "done") and "error" not in job else 1
    if "error" in job and "status" not in job:
        print(f"!! {job['error']}")
        if job.get("body"):
            print(f"   {job['body']}")
        return 1
    status = job.get("status")
    if status == "done":
        lat = f" [{job['duration_ms']}ms]" if job.get("duration_ms") is not None else ""
        dm_tag = f" dm={job['dm']}" if job.get("dm") else ""
        print(f"[ok] {job['type']} ({job['id']}){dm_tag}{lat}")
        result = job.get("result")
        if result is not None:
            formatted = json.dumps(result, indent=2, ensure_ascii=False)
            print(formatted if full else formatted[:4000])
    elif status == "error":
        print(f"[fail] {job['type']} ({job['id']})\n  {job.get('error')}")
        return 1
    else:
        print(f"[{status}] {job.get('id')} — Studio has not picked it up yet. Is the plugin connected?")
        return 2
    for line in job.get("logs") or []:
        print(f"  | {line}")
    return 0


def show_tool_output(label: str, client: BridgeClient, tool_name: str, tool_args: dict, full: bool = False, raw_json: bool = False) -> int:
    try:
        out = execute_tool(client, tool_name, tool_args)
    except Exception as exc:
        if raw_json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2, ensure_ascii=False))
        else:
            print(f"[fail] {label}: {exc}")
        return 1
    if raw_json:
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0
    formatted = json.dumps(out, indent=2, ensure_ascii=False)
    print(f"[ok] {label}")
    print(formatted if full else formatted[:6000])
    return 0

# The ten commands worth knowing first (P4-D6.4). Usage lines are formatted by the
# parser itself and the counts are computed, so this cannot drift the way a
# hand-written cheat sheet does; a renamed subcommand fails loudly instead of
# printing a command that no longer exists.
GUIDE_COMMANDS = (
    ("doctor", "bridge access and peers by default; optional bounded Studio ping or local plugin-version check"),
    ("health", "one-line liveness check; the fastest way to see whether the bridge is up"),
    ("mcp-tools", "every registered MCP tool with its read-only annotation, as JSON"),
    ("survey", "read the whole place in one job (pass includeSource=false for just the tree)"),
    ("check", "offline Luau syntax + undefined-global audit; run it before any write"),
    ("drift", "compare repo Luau against Studio with exact 32-bit FNV-1a hashes"),
    ("edit", "surgical multi_edit on a live script (read it first with `script`)"),
    ("snapshots", "save/restore a script snapshot; restore reports per-script results"),
    ("confirmations", "pending human-in-the-loop confirmations (`approve`/`deny` decide them)"),
    ("kit", "browse the offline roblox-kit catalogue (`prefab`, `template`, `system` spawn from it)"),
)


def print_guide(ap) -> int:
    """Print the shortlist, with usage lines taken from the parser itself."""
    subs = next((a for a in ap._actions  # noqa: SLF001 - argparse keeps choices here
                 if hasattr(a, "choices") and isinstance(getattr(a, "choices", None), dict)
                 and "doctor" in a.choices), None)
    if subs is None:
        print("cannot find the subparser choices; `--help` still lists every command", file=sys.stderr)
        return 1
    kit = Path(__file__).resolve().parents[1] / "roblox-kit"
    prefabs = len(list((kit / "prefabs").glob("*.json")))
    modules = len(list((kit / "modules").glob("*.lua")))
    print(f"arena_studio.py - the {len(GUIDE_COMMANDS)} commands worth knowing first "
          f"({len(subs.choices)} exist; --help lists them all)")
    print()
    broken = []
    for index, (name, why) in enumerate(GUIDE_COMMANDS, 1):
        choice = subs.choices.get(name)
        if choice is None:
            broken.append(name)
            continue
        print(f"{index:2d}. {choice.format_usage().strip().replace('usage: ', '', 1)}")
        print(f"      {why}")
    if broken:
        print(f"\nGUIDE_COMMANDS names subcommand(s) that no longer exist: {', '.join(broken)}",
              file=sys.stderr)
        return 1
    print()
    print(f"Behind these: {len(TOOL_SPECS)} registered MCP tools, and a kit of {modules} modules "
          f"with {prefabs} ready-to-spawn prefabs.")
    print("Writes are gated when the bridge runs with --require-confirm: `confirmations` lists, "
          "`approve`/`deny` decide.")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dm", default="auto", choices=["auto", "edit", "server", "client"], help="Target DataModel context")
    ap.add_argument("--peer", default=None, help="Target specific Studio peer ID")
    ap.add_argument("--full", action="store_true", help="Do not truncate long JSON results")
    ap.add_argument("--json", dest="raw_json", action="store_true", help="Print pure JSON output only")

    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("health")
    doctor = sub.add_parser("doctor", help="read-only bridge diagnostics; optional explicit Studio ping and local plugin-version check")
    doctor.add_argument("--probe-studio", action="store_true",
                        help="send one bounded read-only ping to the selected Studio peer")
    doctor.add_argument("--inspect-installed-plugin", action="store_true",
                        help="check only the ArenaBridge.lua version in the locally discovered plugin folder")
    doctor.add_argument("--probe-timeout", type=_diagnostic_timeout, default=8.0,
                        help="Studio ping wait in seconds (1-30; default 8)")
    doctor.add_argument("--dm", dest="dm", choices=["auto", "edit", "server", "client"],
                        default=argparse.SUPPRESS, help="DataModel selected for the explicit ping")
    doctor.add_argument("--peer", dest="peer", default=argparse.SUPPRESS,
                        help="Target a specific peer ID for the explicit ping")
    doctor.add_argument("--fix", action="store_true",
                        help="scan sibling checkouts on this machine and, when this folder's bridge.token is the one the running bridge expects, unify the mismatching siblings to it (fingerprints only, never tokens)")
    p = sub.add_parser("bus-backup", help="versioned bus-state backup, verification, or validated dry-run restore (local files only)")
    p.add_argument("action", choices=["export", "import", "verify", "rollback"])
    p.add_argument("file", nargs="?", help="backup filename (basename only) under bridge_state/backups/; omit for rollback")
    p.add_argument("--apply", action="store_true", help="perform import; default import is validation-only dry run")
    sub.add_parser("guide", help="print the ten most useful commands, generated from this parser")
    sub.add_parser("peers")
    sub.add_parser("state")
    sub.add_parser("ping")
    sub.add_parser("watch")
    sub.add_parser("mcp-tools")
    sub.add_parser("clear-queue")

    p = sub.add_parser("cancel")
    p.add_argument("job_id")

    p = sub.add_parser("survey", help="read the whole place in one job")
    p.add_argument("--out", default="survey.json")
    p.add_argument("--max-bytes", type=int, default=120000)
    p.add_argument("--no-source", action="store_true")

    p = sub.add_parser("console")
    p.add_argument("--limit", type=int, default=120)
    p.add_argument("--level", default="all", choices=["all", "Error", "Warning", "Output", "Info"])
    p.add_argument("--search", default=None)
    p.add_argument("--since", type=int, default=0)

    p = sub.add_parser("reads")
    p.add_argument("paths", nargs="+")
    p.add_argument("--out", default=None)

    p = sub.add_parser("run")
    p.add_argument("code")

    p = sub.add_parser("runfile")
    p.add_argument("file")

    p = sub.add_parser("build")
    p.add_argument("file")

    p = sub.add_parser("inspect")
    p.add_argument("path", nargs="?", default="game")
    p.add_argument("--depth", type=int, default=2)
    p.add_argument("--summary", action="store_true")

    p = sub.add_parser("search")
    p.add_argument("query", nargs="?", default="")
    p.add_argument("--root", default="game")
    p.add_argument("--class", dest="cls", default=None)
    p.add_argument("--is-a", dest="is_a", default=None)
    p.add_argument("--tag", default=None)
    p.add_argument("--attr", default=None)
    p.add_argument("--limit", type=int, default=60)

    p = sub.add_parser("compare")
    p.add_argument("path_a")
    p.add_argument("path_b")

    p = sub.add_parser("props")
    p.add_argument("paths", nargs="+")

    p = sub.add_parser("set")
    p.add_argument("path")
    p.add_argument("json_props", help='JSON object e.g. \'{"Anchored":true}\'')

    p = sub.add_parser("mass-set")
    p.add_argument("json_props")
    p.add_argument("paths", nargs="+")

    p = sub.add_parser("read")
    p.add_argument("path")
    p.add_argument("--start", type=int, default=None)
    p.add_argument("--end", type=int, default=None)
    p.add_argument("-n", "--numbers", action="store_true")

    p = sub.add_parser("script")
    p.add_argument("parent")
    p.add_argument("name")
    p.add_argument("file")
    p.add_argument("--class", dest="cls", default="Script")
    p.add_argument("--replace", action="store_true", help="Recreate script instance to bust require() cache")

    p = sub.add_parser("edit")
    p.add_argument("path")
    p.add_argument("--old", required=True)
    p.add_argument("--new", required=True)
    p.add_argument("--all", action="store_true")
    p.add_argument("--replace", action="store_true", help="Recreate script instance to bust require() cache")

    p = sub.add_parser("ssearch")
    p.add_argument("query", nargs="?", default="")
    p.add_argument("--root", default=None)

    p = sub.add_parser("grep")
    p.add_argument("pattern")
    p.add_argument("--root", default=None)
    p.add_argument("-i", "--ignore-case", action="store_true")
    p.add_argument("--lua-pattern", action="store_true")
    p.add_argument("-C", "--context", type=int, default=1)

    p = sub.add_parser("replace")
    p.add_argument("find")
    p.add_argument("replacement")
    p.add_argument("--root", default=None)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--replace-instance", action="store_true")

    p = sub.add_parser("open")
    p.add_argument("path", nargs="?", default=None)
    p.add_argument("--line", type=int, default=1)
    p.add_argument("--list", action="store_true")

    p = sub.add_parser("require-fresh")
    p.add_argument("path")
    p.add_argument("--code", default=None)
    p.add_argument("--package-root", default=None)

    p = sub.add_parser("clone")
    p.add_argument("path")
    p.add_argument("--parent", default=None)
    p.add_argument("--name", default=None)
    p.add_argument("--count", type=int, default=1)
    p.add_argument("--offset", type=float, nargs=3, default=None)

    p = sub.add_parser("move")
    p.add_argument("paths", nargs="+")
    p.add_argument("--parent", default=None)
    p.add_argument("--name", default=None)
    p.add_argument("--keep-world", action="store_true")

    p = sub.add_parser("delete")
    p.add_argument("paths", nargs="+")

    p = sub.add_parser("attrs")
    p.add_argument("action", choices=["get", "set", "delete"])
    p.add_argument("path")
    p.add_argument("--data", default=None, help="JSON map for set or comma-separated keys for delete")

    p = sub.add_parser("tags")
    p.add_argument("action", choices=["list_all", "find_tagged", "get", "add", "remove"])
    p.add_argument("--tag", default=None)
    p.add_argument("--paths", nargs="*", default=None)

    p = sub.add_parser("selection")
    p.add_argument("action", nargs="?", default="get", choices=["get", "set", "add", "clear"])
    p.add_argument("paths", nargs="*", default=[])

    p = sub.add_parser("camera")
    p.add_argument("action", nargs="?", default="get", choices=["get", "focus", "set"])
    p.add_argument("--path", default=None)
    p.add_argument("--pos", type=float, nargs=3, default=None)
    p.add_argument("--look", type=float, nargs=3, default=None)
    p.add_argument("--fov", type=float, default=None)

    p = sub.add_parser("undo")
    p.add_argument("--steps", type=int, default=1)
    p = sub.add_parser("redo")
    p.add_argument("--steps", type=int, default=1)

    p = sub.add_parser("terrain")
    p.add_argument("action", choices=["materials", "fill_block", "fill_ball", "fill_cylinder", "fill_wedge", "replace", "clear"])
    p.add_argument("--material", default="Grass")
    p.add_argument("--pos", type=float, nargs=3, default=[0, 0, 0])
    p.add_argument("--size", type=float, nargs=3, default=[32, 8, 32])
    p.add_argument("--radius", type=float, default=16)
    p.add_argument("--confirm-clear-all", action="store_true")

    p = sub.add_parser("insert-asset")
    p.add_argument("asset_id", type=int)
    p.add_argument("--parent", default="Workspace")
    p.add_argument("--keep-scripts", action="store_true")

    p = sub.add_parser("playtest")
    p.add_argument("action", choices=["start_play", "start_run", "stop", "status"])

    p = sub.add_parser("scenario")
    p.add_argument("--mode", default="run", choices=["run", "play"])
    p.add_argument("--warmup", type=float, default=1.5)
    p.add_argument("--server-code", default=None)
    p.add_argument("--client-code", default=None)

    p = sub.add_parser("check", help="local offline Luau compiler + undefined-global check")
    p.add_argument("target")

    p = sub.add_parser("drift", help="exact 32-bit FNV-1a drift check between local dir and Studio")
    p.add_argument("local_dir")
    p.add_argument("studio_root")

    p = sub.add_parser("sync", help="validate, snapshot, and push local Luau dir to Studio in one undo step")
    p.add_argument("local_dir")
    p.add_argument("studio_root")
    p.add_argument("--skip-check", action="store_true")

    p = sub.add_parser("pull", help="export Studio script subtree into local dir")
    p.add_argument("studio_root")
    p.add_argument("local_dir")

    p = sub.add_parser("snapshots")
    p.add_argument("action", nargs="?", default="list", choices=["list", "create", "get", "restore"])
    p.add_argument("--root", default="game")
    p.add_argument("--label", default=None)
    p.add_argument("--id", dest="snap_id", default=None)

    p = sub.add_parser("import-image", help="import PNG/JPG/BMP/URL/repo image directly into Studio & repo")
    p.add_argument("source", help="local file path, https:// URL, or repo asset (e.g. ui/icon_coin.png)")
    p.add_argument("--name", default=None)
    p.add_argument("--subdir", default="imported")
    p.add_argument("--target", default=None, help="optional Studio Instance path to apply onto")
    p.add_argument("--apply-mode", default="auto", choices=["auto", "decal", "texture", "billboard", "surface_gui", "screen_gui"])
    p.add_argument("--face", default="Front")
    p.add_argument("--editable", action="store_true", help="hydrate live EditableImage RGBA buffer")
    p.add_argument("--publish", default="none", choices=["none", "studio", "open_cloud"])
    p.add_argument("--sync-assets", action="store_true")

    p = sub.add_parser("gen-image", help="generate crisp procedural icon/sprite/texture PNG into repo & Studio")
    p.add_argument("preset")
    p.add_argument("--name", default=None)
    p.add_argument("--size", type=int, default=128)
    p.add_argument("--primary", default=None)
    p.add_argument("--secondary", default=None)
    p.add_argument("--target", default=None)
    p.add_argument("--apply-mode", default="auto", choices=["auto", "decal", "texture", "billboard", "surface_gui", "screen_gui"])

    p = sub.add_parser("kit", help="browse built-in skills, Luau modules, prefabs, and repo image assets")
    p.add_argument("category", nargs="?", default="all", choices=["all", "skills", "modules", "templates", "prefabs", "images", "presets", "cloud_icons"])
    p.add_argument("--item", default=None)

    p = sub.add_parser("install-module", help="install one or 'all' 12 Luau modules from roblox-kit/modules into Studio")
    p.add_argument("module", nargs="?", default="all")
    p.add_argument("--parent", default="ReplicatedStorage.Shared")

    p = sub.add_parser("prefab", help="spawn a 3D / UI / VFX / Lighting prefab into Roblox Studio")
    p.add_argument("name")
    p.add_argument("--parent", default=None)
    p.add_argument("--pos", nargs=3, type=float, default=None)
    p.add_argument("--as", dest="override_name", default=None)

    p = sub.add_parser("template", help="install a full UI screen or multi-script gameplay system template into Studio")
    p.add_argument("name", help="full_stud_ui_suite | stud_shop_window | stud_hud_shell | stud_daily_rewards | stud_rebirth_window | stud_rarity_index")

    p = sub.add_parser("icons", help="search 4,811 verified cloud rbxassetid:// UI icons (Stud + Lucide + LucideFill)")
    p.add_argument("query", nargs="?", default="")
    p.add_argument("--pack", default="all", choices=["all", "stud", "lucide", "lucide_fill"])
    p.add_argument("--category", default=None)
    p.add_argument("--limit", type=int, default=40)

    p = sub.add_parser("viewport", help="capture a visual PNG render of Workspace + HUD")
    p.add_argument("--preset", default="perspective", choices=["perspective", "iso_ne", "iso_nw", "top_blueprint", "front"])
    p.add_argument("--no-hud", action="store_true")
    p.add_argument("--out", default="viewport.png")

    p = sub.add_parser("audit-3d", help="run 3D geometry, physics, grounding & spawn obstruction auditor")
    p.add_argument("--path", default="Workspace")
    p.add_argument("--fix-unanchored", action="store_true")
    p.add_argument("--snap-floating", action="store_true")

    p = sub.add_parser("export-place", help="export full Studio session (or offline starter place) to .rbxlx XML")
    p.add_argument("--out", default="roblox-kit/models/StarterPlace.rbxlx")
    p.add_argument("--offline", action="store_true")

    p = sub.add_parser("import-place", help="import a .rbxlx XML place file into Studio")
    p.add_argument("file")
    p.add_argument("--strip-scripts", action="store_true")

    p = sub.add_parser("system", help="install a drop-in server+shared+client system from roblox-kit/systems")
    p.add_argument("name", help="e.g. liveops/codes | liveops/playtime-gifts | monetization/offline-earnings | core/data | all")

    p = sub.add_parser("ops", help="consolidated operations report (peers, queue, tunnel, bus, audit)")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("metrics", help="bridge counters, gauges and latency percentiles")
    p.add_argument("--prometheus", action="store_true")

    p = sub.add_parser("audit", help="read or verify the tamper-evident audit log")
    p.add_argument("--verify", action="store_true")
    p.add_argument("--limit", type=int, default=20)

    p = sub.add_parser("confirmations", help="list MCP write confirmations waiting on a human")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("approve", help="answer a waiting confirmation with approval")
    p.add_argument("request_id")
    p.add_argument("--note", default=None)
    p.add_argument("--remember", action="store_true",
                   help="keep approving this tool for this principal for --confirm-allowance seconds")

    p = sub.add_parser("deny", help="answer a waiting confirmation with a refusal")
    p.add_argument("request_id")
    p.add_argument("--note", default=None)

    p = sub.add_parser("subscriptions", help="live MCP subscription streams")
    p.add_argument("--json", action="store_true")
    p.add_argument("--close", default=None, metavar="SUBSCRIPTION_ID")

    p = sub.add_parser("studios", help="multi-Studio fleet: list, pin, label, broadcast")
    p.add_argument("action", nargs="?", default="list", choices=["list", "pin", "unpin", "label", "broadcast"])
    p.add_argument("--peer", default=None, help="peerId from `studios list`")
    p.add_argument("--place", default=None, help="Place id, as an alternative to --peer")
    p.add_argument("--label", default=None, help="Human label (empty string clears it)")
    p.add_argument("--tool", default="ping_studio",
                   choices=["ping_studio", "get_studio_state", "survey_place", "inspect_instance",
                            "script_read", "get_console_output"],
                   help="Read-only tool to fan out with `broadcast`")
    p.add_argument("--path", default=None, help="Instance/script path for path-based broadcasts")
    p.add_argument("--timeout", type=float, default=20.0)

    p = sub.add_parser("queue", help="inspect, hold or clear the job queue")
    p.add_argument("action", nargs="?", default="status", choices=["status", "pause", "resume", "clear"])
    p.add_argument("--reason", default=None, help="Why the queue is paused (recorded in the audit log)")

    p = sub.add_parser("tunnel", help="supervised public tunnel (cloudflared/ngrok)")
    p.add_argument("action", nargs="?", default="status",
                   choices=["status", "probe", "history", "start", "stop", "restart"])
    p.add_argument("--protocol", default=None, choices=["auto", "http2", "quic"],
                   help="Cloudflare tunnel edge transport (auto falls back to http2 when UDP is blocked)")

    p = sub.add_parser("tokens", help="scoped access tokens (read/write/admin) & rate limits")
    p.add_argument("action", nargs="?", default="list", choices=["list", "create", "revoke", "roles"])
    p.add_argument("--label", default="cli-token")
    p.add_argument("--role", default="write", choices=["read", "write", "admin"])
    p.add_argument("--ttl", type=int, default=None, help="Token lifetime in seconds (default: never expires)")
    p.add_argument("--rate", type=float, default=None, help="Requests per second (0 disables throttling)")
    p.add_argument("--id", default=None, help="Token id to revoke")

    p = sub.add_parser("bus", help="multi-agent coordination bus (presence, messages, tasks)")
    p.add_argument("action", nargs="?", default="agents",
                   choices=["register", "agents", "inbox", "post", "tasks", "task-create", "task-claim",
                            "task-complete", "task-update", "feed", "export", "sweep", "stats"])
    p.add_argument("--agent", default=os.environ.get("ARENA_AGENT_ID", "cli-agent"))
    p.add_argument("--name", default=None)
    p.add_argument("--role", default="agent")
    p.add_argument("--to", default=None)
    p.add_argument("--subject", default="")
    p.add_argument("--body", default="")
    p.add_argument("--kind", default="note")
    p.add_argument("--priority", default="normal")
    p.add_argument("--task", default=None)
    p.add_argument("--title", default="")
    p.add_argument("--detail", default="")
    p.add_argument("--result", default="")
    p.add_argument("--status", default=None)
    p.add_argument("--since", type=int, default=0)
    p.add_argument("--limit", type=int, default=30)
    p.add_argument("--out", default=None, help="Write the exported handoff markdown here")
    p.add_argument("--summary-only", action="store_true",
                   help="export: one line per task, no message log")
    p.add_argument("--offline-seconds", type=float, default=900,
                   help="sweep: how long an agent must be silent before its tasks are released")

    p = sub.add_parser("import-audio", help="import a WAV/OGG/MP3 or built-in CC0 sound into Studio")
    p.add_argument("source", help="local audio file path or repo audio filename (e.g. click_001.wav)")
    p.add_argument("--target", default="SoundService")

    p = sub.add_parser("import-rbxmx", help="import a .rbxmx XML model/UI file into Studio")
    p.add_argument("source", help="path to .rbxmx file or repo model name")
    p.add_argument("--parent", default="Workspace")
    p.add_argument("--strip-scripts", action="store_true")

    p = sub.add_parser("export-rbxmx", help="export a live Studio path to a .rbxmx XML file")
    p.add_argument("path")
    p.add_argument("--out", default=None)

    p = sub.add_parser("audit-ui", help="run multi-viewport responsive UI layout & overlap linter")
    p.add_argument("--path", default="StarterGui")
    p.add_argument("--prefab", default=None)

    p = sub.add_parser("chat", help="Direct Operator <-> Agent Live Chat (push-injected into agent tool loop)")
    p.add_argument("action", nargs="?", default="history", choices=["send", "reply", "poll", "history", "ack"])
    p.add_argument("--message", "-m", default="", help="Chat message text to send")
    p.add_argument("--role", default="operator", choices=["operator", "agent"])
    p.add_argument("--sender", default=None)
    p.add_argument("--pin", action="store_true", help="Pin message as a standing operator directive")
    p.add_argument("--limit", type=int, default=40)

    p = sub.add_parser("import-web-ui", help="Import Web HTML/CSS/Tailwind or preset directly into StarterGui")
    p.add_argument("--preset", default="rpg_hud", choices=["rpg_hud", "shop_grid", "quest_tracker", "inventory_dock", "boss_bar", "dialog_card"])
    p.add_argument("--html", default="", help="Raw HTML/CSS/Tailwind string to convert")
    p.add_argument("--name", default="WebImportedGui")
    p.add_argument("--install", action="store_true", help="Build directly in StarterGui")

    p = sub.add_parser("de-slop", help="Audit and eliminate AI-slop artifacts (em-dashes, filler words, text dumps)")
    p.add_argument("--text", action="append", default=[], help="Inline text(s) to audit and sanitize")
    p.add_argument("--fix", action="store_true", help="Auto-fix live Studio UI labels")

    args = ap.parse_args()
    if args.cmd == "guide":
        return print_guide(ap)   # offline: no client, no token, no request
    if args.cmd == "bus-backup":
        import state_backup
        state_dir = Path(__file__).resolve().parent / "bridge_state"
        if args.action == "rollback":
            if args.file:
                ap.error("rollback does not take a backup filename")
            backup_path = None
        else:
            if not args.file:
                ap.error("export/import require a backup filename")
            name = Path(args.file).name
            if name != args.file or name in ("", ".", ".."):
                ap.error("backup file must be a basename inside bridge_state/backups/")
            backup_path = state_dir / "backups" / name
        try:
            if args.action == "export":
                result = state_backup.create_backup(state_dir / "bus.json", backup_path)
            elif args.action == "verify":
                result = state_backup.verify_backup(backup_path)
            elif args.action == "import":
                result = state_backup.restore_backup(backup_path, state_dir / "bus.json", dry_run=not args.apply)
            else:
                result = state_backup.rollback_restore(state_dir / "bus.json", apply=args.apply)
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            return 1
    client = BridgeClient(base_url=BASE, token=TOKEN)

    if args.cmd == "mcp-tools":
        summary_list = [
            {
                "name": t["name"],
                "title": t["annotations"]["title"],
                "readOnly": t["annotations"]["readOnlyHint"],
                "description": t["description"],
            }
            for t in TOOL_SPECS
        ]
        print(json.dumps({"count": len(summary_list), "tools": summary_list}, indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "check":
        res = run_luau_check(path=args.target)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res["ok"] else 1

    if args.cmd == "doctor":
        result = execute_tool(client, "diagnose_connection", {
            "probeStudio": args.probe_studio,
            "inspectInstalledPlugin": args.inspect_installed_plugin,
            "probeTimeoutSeconds": args.probe_timeout,
            "dm": args.dm,
            "peerId": args.peer,
        })
        if args.raw_json:
            print(json.dumps(result, indent=2, ensure_ascii=False))
        else:
            requested = []
            if args.probe_studio:
                requested.append("one read-only Studio ping")
            if args.inspect_installed_plugin:
                requested.append("local plugin-version inspection")
            suffix = "; requested " + " and ".join(requested) if requested else "; registry-only, no Studio job"
            print("Bridge doctor — read-only diagnostic" + suffix)
            print(f"Overall: {result.get('status', 'unknown')}")
            bridge = result.get("bridge", {})
            print(f"Bridge: {bridge.get('status', 'unknown')} · version {bridge.get('version') or 'unknown'} · auth posture {result.get('readAccess', 'unknown')}")
            peers = result.get("peers", {})
            print(f"Studio peers: {peers.get('status', 'unknown')} · online {peers.get('online', '?')} · stale/offline {peers.get('stale', '?')}")
            if result.get("studioProbe"):
                probe = result["studioProbe"]
                print(f"Studio ping: {probe.get('status', 'unknown')} · {probe.get('roundTripMs', '?')} ms · plugin {probe.get('pluginVersion') or 'unknown'}")
            if result.get("installedPlugin"):
                installed = result["installedPlugin"]
                print(f"Installed plugin: {installed.get('status', 'unknown')} · version {installed.get('version') or 'unknown'}")
            for key in ("localPrerequisites", "storage", "tunnel"):
                item = result.get(key, {})
                print(f"{key}: {item.get('status', 'untested')}")
            for check in result.get("checks", []):
                print(f"- {check.get('severity', 'info')}: {check.get('code', 'check')} — {check.get('nextStep', '')}")
            for limitation in result.get("limitations", []):
                print(f"Limit: {limitation}")
            if not args.fix:
                print("No files or place content were changed.")
        if args.fix:
            # I3 (2026-12-27): multi-checkout token drift repair. The running
            # bridge's expected fingerprint comes from its authenticated
            # health (never the token itself). Sibling bridge.token files are
            # unified ONLY when this folder's own token is the expected one,
            # so doctor can never silently re-key another folder's bridge.
            import importlib.util
            here_dir = Path(__file__).resolve().parent
            expected_fp = (result.get("pluginAuth") or {}).get("expectedFingerprint")
            print("\ndoctor --fix: scanning sibling checkouts (fingerprints only)...")
            spec = importlib.util.spec_from_file_location("arena_bridge_setup", here_dir / "setup.py")
            setup_mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(setup_mod)
            local_token_path = here_dir / "bridge.token"
            local_token = local_token_path.read_text(encoding="utf-8").strip() if local_token_path.is_file() else ""
            if expected_fp and local_token and token_fingerprint(local_token) == expected_fp:
                rows = setup_mod.fix_sibling_checkouts(local_token)
                if not rows:
                    print("  no sibling checkouts found (parent folder, ~/Downloads, ~).")
                for row in rows:
                    shown = row["fingerprint"] or "(no bridge.token yet)"
                    print(f"  {row['path']}\n    fingerprint {shown} -> {row['action']}")
                print("Sibling bridge.token files unified. Re-run `python3 setup.py --install-only` in this folder, restart the bridge and Studio.")
            else:
                rows = setup_mod.scan_sibling_checkouts(expected_fingerprint=expected_fp)
                matching = [r["path"] for r in rows if r["matches"] is True]
                for row in rows:
                    shown = row["fingerprint"] or "(no bridge.token yet)"
                    state_word = "matches this bridge" if row["matches"] else "does not match this bridge"
                    print(f"  {row['path']}\n    fingerprint {shown} -> {state_word}")
                if matching:
                    print(f"This folder's bridge.token is not the running bridge's token. Run `python3 setup.py --fix` in {matching[0]} (the folder whose token this bridge expects), then restart that bridge and Studio.")
                elif expected_fp:
                    print("No scanned checkout holds this bridge's token. Run `python3 setup.py --fix` in the folder whose bridge is actually running, then restart Studio.")
                else:
                    print("The bridge reported no expected token fingerprint (open-auth or older bridge); run `python3 setup.py --fix` in the folder whose bridge is running to unify sibling checkouts.")
        probe_failed = args.probe_studio and result.get("studioProbe", {}).get("status") != "responded"
        plugin_failed = (args.inspect_installed_plugin
                         and result.get("installedPlugin", {}).get("status") in {
                             "older_than_bundled", "not_installed", "unsafe_path", "unreadable",
                             "file_too_large", "unknown_version", "unknown_bundled_version",
                         })
        return 0 if result.get("status") == "connected" and not probe_failed and not plugin_failed else 1

    if args.cmd == "health":
        print(json.dumps(call("GET", "/api/health"), indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "peers":
        print(json.dumps(call("GET", "/api/peers"), indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "state":
        return show_tool_output("get_studio_state", client, "get_studio_state", {"dm": args.dm, "peerId": args.peer}, args.full, args.raw_json)

    if args.cmd == "cancel":
        print(json.dumps(call("POST", f"/api/jobs/{args.job_id}/cancel"), indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "clear-queue":
        print(json.dumps(call("POST", "/api/queue/clear"), indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "studios":
        if args.action == "pin":
            body = {"action": "set_active"}
            if args.peer:
                body["peerId"] = args.peer
            if args.place:
                body["placeId"] = int(args.place)
            out = call("POST", "/api/studios", body)
        elif args.action == "unpin":
            out = call("POST", "/api/studios", {"action": "clear_active"})
        elif args.action == "label":
            out = call("POST", "/api/studios", {"action": "label", "peerId": args.peer,
                                                "label": args.label or ""})
        elif args.action == "broadcast":
            out = call("POST", "/api/studios", {
                "action": "broadcast",
                "tool": args.tool,
                "path": args.path,
                "timeout": args.timeout,
            })
        else:
            out = call("GET", "/api/studios")
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0 if "error" not in out else 1

    if args.cmd == "queue":
        if args.action == "pause":
            out = call("POST", "/api/queue/pause", {"reason": args.reason or "paused from the CLI"})
        elif args.action == "resume":
            out = call("POST", "/api/queue/resume", {})
        elif args.action == "clear":
            out = call("POST", "/api/queue/clear")
        else:
            ops = call("GET", "/api/ops")
            if "error" in ops:
                out = ops
            else:
                queue = ops.get("queue") or {}
                sweeper = ops.get("sweeper") or {}
                latency = ops.get("jobLatency") or {}
                out = {
                    "queue": queue,
                    "sweeper": sweeper,
                    "jobLatency": latency,
                    "recentJobs": (ops.get("recentJobs") or [])[:5],
                }
                if not latency:
                    out["note"] = "no completed jobs yet — latency fills in as work runs"
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0 if "error" not in out else 1

    if args.cmd == "watch":
        print(f"watching {BASE} — ctrl-c to stop")
        seen = set()
        while True:
            state = call("GET", "/api/state", timeout=15)
            link = "connected" if state.get("studio_connected") else "waiting"
            for job in reversed(state.get("recent", [])):
                key = (job["id"], job["status"])
                if key not in seen and job["status"] in ("done", "error"):
                    seen.add(key)
                    mark = "ok  " if job["status"] == "done" else "FAIL"
                    print(f"[{mark}] {job['type']:<16} {job.get('note') or ''} {job.get('error') or ''}")
            print(f"\r studio: {link}  queued: {state.get('queued', 0)}   ", end="", flush=True)
            time.sleep(2)

    if args.cmd == "survey":
        job = submit("survey", {
            "maxScriptBytes": args.max_bytes,
            "includeSource": not args.no_source,
        }, "survey place", wait=120, dm=args.dm, peer_id=args.peer)
        if job.get("status") != "done":
            return show(job, args.full, args.raw_json)
        result = job["result"]
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(result, fh, indent=2, ensure_ascii=False)
        if args.raw_json:
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0
        place = result.get("place", {})
        totals = result.get("totals", {})
        print(f"[ok] surveyed '{place.get('name')}' (placeId {place.get('placeId')})")
        print(f"     {totals.get('instancesVisited')} instances, {totals.get('scripts')} scripts, {totals.get('sourceBytesReturned')} bytes of source")
        if totals.get("scriptsWithheld"):
            print(f"     {totals['scriptsWithheld']} scripts over budget — pull them with: arena_studio.py reads <path> ...")
        if totals.get("visitCapHit"):
            print("     NOTE: hit the instance visit cap; place is very large")
        census = result.get("census", {})
        top = sorted(census.items(), key=lambda kv: -kv[1])[:8]
        print("     top classes: " + ", ".join(f"{k}x{v}" for k, v in top))
        print(f"     full JSON -> {args.out}")
        return 0

    if args.cmd == "console":
        job = submit("console", {
            "limit": args.limit,
            "level": args.level,
            "search": args.search,
            "sinceIndex": args.since,
        }, "console", wait=30, dm=args.dm, peer_id=args.peer)
        if job.get("status") != "done" or args.raw_json:
            return show(job, args.full, args.raw_json)
        for line in job["result"].get("lines", []):
            print(f"  {line['type'][:4]:<4} {line['message']}")
        return 0

    if args.cmd == "reads":
        job = submit("read_scripts", {"paths": args.paths}, "read scripts", wait=90, dm=args.dm, peer_id=args.peer)
        if job.get("status") != "done" or args.raw_json:
            return show(job, args.full, args.raw_json)
        if args.out:
            with open(args.out, "w", encoding="utf-8") as fh:
                json.dump(job["result"], fh, indent=2, ensure_ascii=False)
            print(f"[ok] {len(job['result']['scripts'])} scripts -> {args.out}")
        else:
            for entry in job["result"]["scripts"]:
                print(f"----- {entry['path']} (hash={entry.get('hash','?')}) -----")
                print(entry.get("source") or entry.get("error"))
        return 0

    if args.cmd == "ping":
        return show(submit("ping", {}, "ping", wait=30, dm=args.dm, peer_id=args.peer), args.full, args.raw_json)

    if args.cmd == "run":
        return show(submit("run_luau", {"code": args.code}, "inline luau", dm=args.dm, peer_id=args.peer), args.full, args.raw_json)

    if args.cmd == "runfile":
        code = Path(args.file).read_text(encoding="utf-8")
        return show(submit("run_luau", {"code": code}, os.path.basename(args.file), dm=args.dm, peer_id=args.peer), args.full, args.raw_json)

    if args.cmd == "build":
        spec = json.loads(Path(args.file).read_text(encoding="utf-8"))
        return show(submit("build", spec, os.path.basename(args.file), dm=args.dm, peer_id=args.peer), args.full, args.raw_json)

    if args.cmd == "inspect":
        return show(submit("inspect", {
            "path": args.path,
            "depth": args.depth,
            "descendantSummary": args.summary,
        }, f"inspect {args.path}", dm=args.dm, peer_id=args.peer), args.full, args.raw_json)

    if args.cmd == "search":
        targs = {"query": args.query, "root": args.root, "limit": args.limit, "dm": args.dm, "peerId": args.peer}
        if args.cls:
            targs["className"] = args.cls
        if args.is_a:
            targs["isA"] = args.is_a
        if args.tag:
            targs["tag"] = args.tag
        if args.attr:
            targs["attribute"] = args.attr
        return show_tool_output("search_game_tree", client, "search_game_tree", targs, args.full, args.raw_json)

    if args.cmd == "compare":
        return show_tool_output("compare_instances", client, "compare_instances", {
            "pathA": args.path_a, "pathB": args.path_b, "dm": args.dm, "peerId": args.peer
        }, args.full, args.raw_json)

    if args.cmd == "props":
        return show_tool_output("get_properties", client, "get_properties", {
            "paths": args.paths, "dm": args.dm, "peerId": args.peer
        }, args.full, args.raw_json)

    if args.cmd == "set":
        return show_tool_output("set_properties", client, "set_properties", {
            "path": args.path, "properties": json.loads(args.json_props), "dm": args.dm, "peerId": args.peer
        }, args.full, args.raw_json)

    if args.cmd == "mass-set":
        return show_tool_output("mass_set_properties", client, "mass_set_properties", {
            "paths": args.paths, "properties": json.loads(args.json_props), "dm": args.dm, "peerId": args.peer
        }, args.full, args.raw_json)

    if args.cmd == "read":
        payload = {"path": args.path, "withLineNumbers": args.numbers}
        if args.start is not None:
            payload["startLine"] = args.start
        if args.end is not None:
            payload["endLine"] = args.end
        return show(submit("read_script", payload, f"read {args.path}", dm=args.dm, peer_id=args.peer), args.full, args.raw_json)

    if args.cmd == "script":
        source = Path(args.file).read_text(encoding="utf-8")
        return show_tool_output(f"write {args.name}", client, "write_script", {
            "parent": args.parent,
            "name": args.name,
            "className": args.cls,
            "source": source,
            "replaceInstance": args.replace,
            "dm": args.dm,
            "peerId": args.peer,
        }, args.full, args.raw_json)

    if args.cmd == "edit":
        return show_tool_output(f"multi_edit {args.path}", client, "multi_edit", {
            "path": args.path,
            "edits": [{"oldText": args.old, "newText": args.new, "replaceAll": args.all}],
            "replaceInstance": args.replace,
            "dm": args.dm,
            "peerId": args.peer,
        }, args.full, args.raw_json)

    if args.cmd == "ssearch":
        return show_tool_output("script_search", client, "script_search", {
            "query": args.query, "root": args.root, "dm": args.dm, "peerId": args.peer
        }, args.full, args.raw_json)

    if args.cmd == "grep":
        return show_tool_output("script_grep", client, "script_grep", {
            "pattern": args.pattern,
            "root": args.root,
            "caseSensitive": not args.ignore_case,
            "isPattern": args.lua_pattern,
            "contextLines": args.context,
            "dm": args.dm,
            "peerId": args.peer,
        }, args.full, args.raw_json)

    if args.cmd == "replace":
        return show_tool_output("find_and_replace_scripts", client, "find_and_replace_scripts", {
            "find": args.find,
            "replace": args.replacement,
            "root": args.root,
            "dryRun": args.dry_run,
            "replaceInstance": args.replace_instance,
            "dm": args.dm,
            "peerId": args.peer,
        }, args.full, args.raw_json)

    if args.cmd == "open":
        return show_tool_output("open_script_in_editor", client, "open_script_in_editor", {
            "path": args.path, "line": args.line, "listOnly": args.list or not args.path, "peerId": args.peer
        }, args.full, args.raw_json)

    if args.cmd == "require-fresh":
        return show_tool_output("require_fresh", client, "require_fresh", {
            "path": args.path, "code": args.code, "packageRoot": args.package_root, "dm": args.dm, "peerId": args.peer
        }, args.full, args.raw_json)

    if args.cmd == "clone":
        targs = {"path": args.path, "count": args.count, "dm": args.dm, "peerId": args.peer}
        if args.parent:
            targs["parent"] = args.parent
        if args.name:
            targs["newName"] = args.name
        if args.offset:
            targs["offset"] = args.offset
        return show_tool_output("clone_instance", client, "clone_instance", targs, args.full, args.raw_json)

    if args.cmd == "move":
        targs = {"paths": args.paths, "preserveWorldPosition": args.keep_world, "dm": args.dm, "peerId": args.peer}
        if args.parent:
            targs["newParent"] = args.parent
        if args.name:
            targs["newName"] = args.name
        return show_tool_output("reparent_or_rename", client, "reparent_or_rename", targs, args.full, args.raw_json)

    if args.cmd == "delete":
        payload = {"path": args.paths[0]} if len(args.paths) == 1 else {"paths": args.paths}
        return show(submit("delete", payload, f"delete {','.join(args.paths)}", dm=args.dm, peer_id=args.peer), args.full, args.raw_json)

    if args.cmd == "attrs":
        targs = {"action": args.action, "paths": [args.path], "dm": args.dm, "peerId": args.peer}
        if args.action == "set" and args.data:
            targs["attributes"] = json.loads(args.data)
        elif args.action == "delete" and args.data:
            targs["keys"] = [k.strip() for k in args.data.split(",") if k.strip()]
        return show_tool_output("manage_attributes", client, "manage_attributes", targs, args.full, args.raw_json)

    if args.cmd == "tags":
        return show_tool_output("manage_tags", client, "manage_tags", {
            "action": args.action, "tag": args.tag, "paths": args.paths, "dm": args.dm, "peerId": args.peer
        }, args.full, args.raw_json)

    if args.cmd == "selection":
        return show_tool_output("manage_selection", client, "manage_selection", {
            "action": args.action, "paths": args.paths, "peerId": args.peer
        }, args.full, args.raw_json)

    if args.cmd == "camera":
        targs = {"action": args.action, "dm": args.dm, "peerId": args.peer}
        if args.path:
            targs["path"] = args.path
        if args.pos:
            targs["position"] = args.pos
        if args.look:
            targs["lookAt"] = args.look
        if args.fov:
            targs["fov"] = args.fov
        return show_tool_output("manage_camera", client, "manage_camera", targs, args.full, args.raw_json)

    if args.cmd == "undo":
        return show_tool_output("undo", client, "undo_redo", {"action": "undo", "steps": args.steps, "peerId": args.peer}, args.full, args.raw_json)

    if args.cmd == "redo":
        return show_tool_output("redo", client, "undo_redo", {"action": "redo", "steps": args.steps, "peerId": args.peer}, args.full, args.raw_json)

    if args.cmd == "terrain":
        return show_tool_output("edit_terrain", client, "edit_terrain", {
            "action": args.action,
            "material": args.material,
            "position": args.pos,
            "size": args.size,
            "radius": args.radius,
            "confirmClearAll": args.confirm_clear_all,
            "peerId": args.peer,
        }, args.full, args.raw_json)

    if args.cmd == "insert-asset":
        return show_tool_output("insert_asset", client, "insert_asset", {
            "assetId": args.asset_id,
            "parent": args.parent,
            "stripScripts": not args.keep_scripts,
            "peerId": args.peer,
        }, args.full, args.raw_json)

    if args.cmd == "playtest":
        return show_tool_output("start_stop_play", client, "start_stop_play", {
            "action": args.action, "peerId": args.peer
        }, args.full, args.raw_json)

    if args.cmd == "scenario":
        return show_tool_output("run_playtest_scenario", client, "run_playtest_scenario", {
            "mode": args.mode,
            "warmupSeconds": args.warmup,
            "serverCode": args.server_code,
            "clientCode": args.client_code,
        }, args.full, args.raw_json)

    if args.cmd == "drift":
        return show_tool_output("drift_check", client, "drift_and_sync", {
            "mode": "check", "localDir": args.local_dir, "studioRoot": args.studio_root, "peerId": args.peer
        }, args.full, args.raw_json)

    if args.cmd == "sync":
        return show_tool_output("sync_push", client, "drift_and_sync", {
            "mode": "push",
            "localDir": args.local_dir,
            "studioRoot": args.studio_root,
            "skipCheck": args.skip_check,
            "peerId": args.peer,
        }, args.full, args.raw_json)

    if args.cmd == "pull":
        return show_tool_output("sync_pull", client, "drift_and_sync", {
            "mode": "pull", "localDir": args.local_dir, "studioRoot": args.studio_root, "peerId": args.peer
        }, args.full, args.raw_json)

    if args.cmd == "snapshots":
        return show_tool_output("manage_snapshots", client, "manage_snapshots", {
            "action": args.action,
            "root": args.root,
            "label": args.label,
            "snapshotId": args.snap_id,
            "peerId": args.peer,
        }, args.full, args.raw_json)

    if args.cmd == "kit":
        return show_tool_output("browse_kit", client, "browse_kit", {
            "category": args.category,
            "item": args.item,
        }, True, args.raw_json)

    if args.cmd == "import-image":
        src = args.source
        targs = {
            "name": args.name,
            "saveSubdir": args.subdir,
            "targetPath": args.target,
            "applyMode": args.apply_mode,
            "face": args.face,
            "useEditableImage": args.editable,
            "publishVia": args.publish,
            "syncAssetsModule": args.sync_assets,
            "peerId": args.peer,
        }
        if src.startswith("http://") or src.startswith("https://"):
            targs["imageUrl"] = src
        elif Path(src).is_file():
            targs["filePath"] = str(Path(src).resolve())
        else:
            targs["repoAsset"] = src
        return show_tool_output("import_image", client, "import_image", targs, args.full, args.raw_json)

    if args.cmd == "gen-image":
        return show_tool_output("generate_procedural_image", client, "generate_procedural_image", {
            "preset": args.preset,
            "name": args.name,
            "width": args.size,
            "height": args.size,
            "primaryColor": args.primary,
            "secondaryColor": args.secondary,
            "targetPath": args.target,
            "applyMode": args.apply_mode,
            "peerId": args.peer,
        }, args.full, args.raw_json)

    if args.cmd == "install-module":
        return show_tool_output("install_kit_module", client, "install_kit_module", {
            "module": args.module,
            "parent": args.parent,
            "peerId": args.peer,
        }, args.full, args.raw_json)

    if args.cmd == "prefab":
        return show_tool_output("spawn_prefab", client, "spawn_prefab", {
            "prefab": args.name,
            "parent": args.parent,
            "position": args.pos,
            "name": args.override_name,
            "peerId": args.peer,
        }, args.full, args.raw_json)

    if args.cmd == "template":
        return show_tool_output("install_template", client, "install_template", {
            "template": args.name,
            "peerId": args.peer,
        }, args.full, args.raw_json)

    if args.cmd == "icons":
        return show_tool_output("search_cloud_icons", client, "search_cloud_icons", {
            "query": args.query,
            "pack": args.pack,
            "category": args.category,
            "limit": args.limit,
        }, True, args.raw_json)

    if args.cmd == "system":
        return show_tool_output("install_dropin_system", client, "install_dropin_system", {
            "system": args.name,
            "peerId": args.peer,
        }, args.full, args.raw_json)

    # ---------------------------- v5 ops & bus ----------------------------
    if args.cmd == "ops":
        data = call("GET", "/api/ops")
        if args.json:
            print(json.dumps(data, indent=2, ensure_ascii=False))
        else:
            h = data.get("health", {})
            t = data.get("tunnel", {})
            b = data.get("bus", {})
            print(f"bridge v{data.get('version')}  uptime {data.get('uptimeSeconds')}s")
            print(f"studio   : {'connected' if h.get('studio_connected') else 'waiting'}  peers={len(h.get('peers', []))}  queue={h.get('queued')}")
            print(f"tunnel   : {t.get('state')}  {t.get('publicUrl') or '—'}")
            print(f"agents   : {b.get('agentsOnline', 0)} online / {b.get('agents', 0)}  tasks open={sum(v for k, v in (b.get('taskCounts') or {}).items() if k in ('todo','in_progress','blocked'))}")
            rows = data.get("openTasks") or []
            if rows:
                print("\nopen tasks:")
                for row in rows[:10]:
                    print(f"  [{row['status']:11}] {row['priority']:8} {row['title']}  ({row.get('assignee') or 'unclaimed'})")
            audit = data.get("audit") or []
            if audit:
                print("\nrecent audit:")
                for e in audit[:5]:
                    print(f"  {e['seq']:>4} {e['action']:<22} {e['actor']:<20} {e['outcome']}")
        return 0

    if args.cmd == "metrics":
        if args.prometheus:
            print(call_text("GET", "/api/metrics?format=prometheus"))
            return 0
        data = call("GET", "/api/metrics")
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "audit":
        path = "/api/audit?verify=1" if args.verify else f"/api/audit?limit={args.limit}"
        print(json.dumps(call("GET", path), indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "confirmations":
        data = call("GET", "/api/confirmations")
        if args.json:
            print(json.dumps(data, indent=2, ensure_ascii=False))
            return 0
        gate = data.get("mode", "off")
        print(f"confirmations: mode={gate}  pending={len(data.get('pending') or [])}")
        counters = data.get("counters") or {}
        if counters:
            print("           this process: " + ", ".join(f"{k}={v}" for k, v in counters.items()))
        for row in data.get("pending") or []:
            print(f"  {row['requestId']}  {row['tool']:<26} expires in {row.get('secondsRemaining')}s")
            print(f"    args: {row.get('argumentsPreview') or ''}")
            print(f"    approve: python3 arena_studio.py approve {row['requestId']}")
        if not (data.get("pending") or []):
            print("  (nothing waiting — approve is only needed when the bridge runs with --require-confirm)")
        return 0

    if args.cmd in ("approve", "deny"):
        body = {"action": args.cmd, "requestId": args.request_id, "source": "cli"}
        if args.note:
            body["note"] = args.note
        if args.cmd == "approve" and getattr(args, "remember", False):
            body["remember"] = True
        try:
            data = call("POST", "/api/confirmations", body)
        except SystemExit:
            raise
        except Exception as exc:  # noqa: BLE001 - surface the bridge's reason, not a stack
            print(f"{args.cmd} failed: {exc}", file=sys.stderr)
            print("the request may already be answered, expired, or belong to another bridge process",
                  file=sys.stderr)
            return 2
        state = data.get("state", "?")
        verb = "approved" if state == "approved" else ("denied" if state == "denied" else state)
        print(f"{args.request_id} {verb}"
              + (f"  (allowance for {data.get('allowanceSeconds')}s)" if data.get("remembered") else ""))
        if state in ("approved", "denied"):
            print("the blocked tool call resumes on the client's next retry (or immediately, if it is waiting)")
        return 0 if state in ("approved", "denied") else 2

    if args.cmd == "subscriptions":
        if args.close:
            print(json.dumps(call("POST", "/api/subscriptions/close", {"subscriptionId": args.close}),
                             indent=2, ensure_ascii=False))
            return 0
        data = call("GET", "/api/subscriptions")
        if args.json:
            print(json.dumps(data, indent=2, ensure_ascii=False))
            return 0
        rows = data.get("subscriptions") or []
        print(f"subscriptions: {len(rows)} live")
        for row in rows:
            print(f"  {row.get('subscriptionId')}  {', '.join(row.get('types') or [])}"
                  f"  since {row.get('ageSeconds', 0)}s  emitted={row.get('emitted')}")
        if not rows:
            print("  (agents stream with subscriptions/listen on the modern MCP era)")
        return 0

    if args.cmd == "tunnel":
        if args.action == "status":
            print(json.dumps(call("GET", "/api/tunnel"), indent=2, ensure_ascii=False))
        else:
            payload = {"action": args.action}
            if args.protocol:
                payload["protocol"] = args.protocol
            print(json.dumps(call("POST", "/api/tunnel", payload, timeout=120), indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "tokens":
        payload = {"action": args.action}
        if args.action == "create":
            payload.update({"label": args.label, "role": args.role})
            if args.ttl:
                payload["ttlSeconds"] = args.ttl
            if args.rate is not None:
                payload["rateLimitPerSecond"] = args.rate
        if args.action == "revoke":
            if not args.id:
                print("--id is required for revoke", file=sys.stderr)
                return 2
            payload["id"] = args.id
        print(json.dumps(call("POST", "/api/tokens", payload), indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "bus":
        payload = {"action": args.action.replace("-", "_")}
        payload["agentId"] = args.agent
        mapping = {
            "name": "name", "role": "role", "to": "to", "subject": "subject", "body": "body",
            "kind": "kind", "priority": "priority", "title": "title", "detail": "detail",
            "result": "result", "since": "since", "limit": "limit",
        }
        for attr, key in mapping.items():
            value = getattr(args, attr, None)
            if value not in (None, "", 0):
                payload[key] = value
        if args.task:
            payload["taskId"] = args.task
        if args.status:
            payload["status"] = args.status
        if args.out:
            payload["path"] = args.out
        if getattr(args, "summary_only", False):
            payload["summaryOnly"] = True
        if args.action == "sweep":
            payload["offlineSeconds"] = getattr(args, "offline_seconds", 900)
        result = call("POST", "/api/bus", payload)
        if args.action == "export" and isinstance(result, dict) and result.get("markdown"):
            print(result["markdown"])
            if result.get("path"):
                print(f"\n[written] {result['path']}", file=sys.stderr)
            return 0
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "import-audio":
        targs = {"targetPath": args.target, "peerId": args.peer}
        if Path(args.source).is_file():
            targs["filePath"] = str(Path(args.source).resolve())
        else:
            targs["repoAudio"] = args.source
        return show_tool_output("import_audio", client, "import_audio", targs, args.full, args.raw_json)

    if args.cmd == "import-rbxmx":
        targs = {"parent": args.parent, "stripScripts": args.strip_scripts, "peerId": args.peer}
        if Path(args.source).is_file():
            targs["filePath"] = str(Path(args.source).resolve())
        else:
            targs["repoModel"] = args.source
        return show_tool_output("import_rbxmx", client, "import_rbxmx", targs, args.full, args.raw_json)

    if args.cmd == "export-rbxmx":
        return show_tool_output("export_rbxmx", client, "export_rbxmx", {
            "path": args.path,
            "outputFile": args.out,
            "peerId": args.peer,
        }, args.full, args.raw_json)

    if args.cmd == "audit-ui":
        return show_tool_output("audit_ui_layout", client, "audit_ui_layout", {
            "path": args.path,
            "prefab": args.prefab,
            "peerId": args.peer,
        }, True, args.raw_json)

    if args.cmd == "viewport":
        return show_tool_output("capture_viewport", client, "capture_viewport", {
            "preset": args.preset,
            "includeHud": not args.no_hud,
            "saveFile": args.out,
            "peerId": args.peer,
        }, True, args.raw_json)

    if args.cmd == "audit-3d":
        return show_tool_output("audit_3d_scene", client, "audit_3d_scene", {
            "path": args.path,
            "autoFixUnanchored": args.fix_unanchored,
            "snapFloating": args.snap_floating,
            "peerId": args.peer,
        }, True, args.raw_json)

    if args.cmd == "export-place":
        return show_tool_output("export_place_rbxlx", client, "export_place_rbxlx", {
            "outputFile": args.out,
            "offlineStarterPlace": args.offline,
            "peerId": args.peer,
        }, True, args.raw_json)

    if args.cmd == "import-place":
        return show_tool_output("import_place_rbxlx", client, "import_place_rbxlx", {
            "filePath": args.file,
            "stripScripts": args.strip_scripts,
            "peerId": args.peer,
        }, True, args.raw_json)

    if args.cmd == "chat":
        if args.action == "history":
            print(json.dumps(call("GET", f"/api/chat?limit={args.limit}"), indent=2, ensure_ascii=False))
            return 0
        payload = {
            "action": args.action,
            "role": args.role,
            "sender": args.sender or ("Operator" if args.role == "operator" else "Agent"),
            "text": args.message,
            "pinned": bool(args.pin),
            "limit": args.limit,
        }
        print(json.dumps(call("POST", "/api/chat", payload), indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "import-web-ui":
        return show_tool_output("import_ui_from_web", client, "import_ui_from_web", {
            "preset": args.preset,
            "html": args.html,
            "guiName": args.name,
            "deSlop": True,
            "installInStudio": bool(args.install),
            "peerId": args.peer,
        }, True, args.raw_json)

    if args.cmd == "de-slop":
        return show_tool_output("de_slop_audit", client, "de_slop_audit", {
            "texts": args.text,
            "includeStudio": True,
            "autoFix": bool(args.fix),
            "peerId": args.peer,
        }, True, args.raw_json)

    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
