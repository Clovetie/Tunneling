#!/usr/bin/env python3
"""
setup.py — One command to install, configure, and run the Arena <-> Roblox
Studio Bridge & MCP Server (v8.6.5).

What it does:
  1. Creates or reuses a shared secret in bridge.token — and if bridge.token is
     missing (e.g. a freshly extracted branch ZIP!), automatically recovers the
     active token from an already-installed ArenaBridge.lua in your Studio
     Plugins directory so you NEVER hit HTTP 401 token mismatches!
  2. Writes ArenaBridge.lua v8.6.5 into your OS Roblox Studio Plugins folder with
     the port + token baked in (leaving the tracked repo source file clean).
  3. Starts server.py v8.6.5 on :8077 (serving Studio polling, REST CLI, Web
     Dashboard, AND Streamable HTTP MCP at http://127.0.0.1:8077/mcp).
  4. Optionally writes .mcp.json + .vscode/mcp.json (`--write-mcp`) for
     Claude Code / Cursor / VS Code (both config dialects; see docs/VS_CODE.md)
     and/or opens a supervised cloudflared/ngrok tunnel (`--tunnel`).

Usage:
    python3 setup.py                        # install plugin + run server & HTTP MCP
    python3 setup.py --write-mcp            # also write .mcp.json config
    python3 setup.py --tunnel               # also expose via cloudflared tunnel
    python3 setup.py --install-only         # install/sync Studio plugin & exit
    python3 setup.py --rotate               # mint fresh token & reinstall plugin
    python3 setup.py --fix                  # unify sibling checkouts' bridge.token, install plugin & exit
    python3 setup.py --read-only            # run in Read-Only Inspector mode
"""

import argparse
import json
import os
import platform
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
TOKEN_FILE = HERE / "bridge.token"
PLUGIN_SRC = HERE / "ArenaBridge.lua"
DIST = HERE / "dist"
# v6.1.0 (P0-S5): the demo literal is defined exactly once, in auth_core.
# Importing it (rather than copying it a fifth time) is what lets the bridge
# *refuse* it: `TokenStore.authenticate` rejects PLACEHOLDER_TOKEN, so a
# plugin baked with it can never talk to a real server.
sys.path.insert(0, str(HERE))
from auth_core import PLACEHOLDER_TOKEN, token_fingerprint  # noqa: E402

TUNNEL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
BAKED_TOKEN_RE = re.compile(r'local BRIDGE_TOKEN = "([^"]*)"')

CYAN, GREEN, YELLOW, RED, DIM, BOLD, OFF = (
    "\033[36m", "\033[32m", "\033[33m", "\033[31m", "\033[2m", "\033[1m", "\033[0m"
)
if platform.system() == "Windows" and not os.environ.get("WT_SESSION"):
    CYAN = GREEN = YELLOW = RED = DIM = BOLD = OFF = ""


def say(msg: str, colour: str = ""):
    print(f"{colour}{msg}{OFF}", flush=True)


# ---------------------------------------------------------------------------
# OS Plugin Directory Discovery
# ---------------------------------------------------------------------------

def plugins_dir():
    system = platform.system()
    if system == "Windows":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            return Path(local) / "Roblox" / "Plugins"
    elif system == "Darwin":
        candidates = [
            Path.home() / "Documents" / "Roblox" / "Plugins",
            Path.home() / "Library" / "Application Support" / "Roblox" / "Plugins",
        ]
        for path in candidates:
            if path.exists():
                return path
        return candidates[0]
    return None


# ---------------------------------------------------------------------------
# Token Management (with automatic recovery from installed Studio plugin!)
# ---------------------------------------------------------------------------

def _token_works_against_running_server(token: str, port: int) -> bool:
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/peers?token={token}", method="GET"
        )
        with urllib.request.urlopen(req, timeout=1.0) as resp:
            return resp.status == 200
    except Exception:
        return False


def recover_existing_installed_token(explicit_dir=None) -> str:
    """Prevent the HTTP 401 token mismatch trap when running in a fresh folder:
    inspect any already-installed ArenaBridge.lua in Studio's Plugins folder.
    """
    target_dir = Path(explicit_dir) if explicit_dir else plugins_dir()
    if not target_dir:
        return ""
    installed = target_dir / "ArenaBridge.lua"
    if not installed.is_file():
        return ""
    try:
        txt = installed.read_text(encoding="utf-8", errors="replace")
        m = BAKED_TOKEN_RE.search(txt)
        if m:
            tok = m.group(1).strip()
            if tok and tok != PLACEHOLDER_TOKEN:
                return tok
    except OSError:
        pass
    return ""


def _write_token_file(token: str):
    TOKEN_FILE.write_text(token, encoding="utf-8")
    try:
        os.chmod(TOKEN_FILE, 0o600)
    except OSError:
        pass


def get_token(rotate: bool = False, explicit_dir=None, preferred_port: int = 8077) -> str:
    if TOKEN_FILE.is_file() and not rotate:
        token = TOKEN_FILE.read_text(encoding="utf-8").strip()
        if token:
            try:
                os.chmod(TOKEN_FILE, 0o600)
            except OSError:
                pass
            return token

    if not rotate:
        env_tok = os.environ.get("BRIDGE_TOKEN", "").strip()
        if env_tok and env_tok != PLACEHOLDER_TOKEN:
            _write_token_file(env_tok)
            return env_tok

        recovered = recover_existing_installed_token(explicit_dir=explicit_dir)
        if recovered:
            _write_token_file(recovered)
            live = _token_works_against_running_server(recovered, preferred_port)
            extra = " (verified against running server)" if live else ""
            say(f"  recovered active token from installed ArenaBridge.lua -> bridge.token{extra}", GREEN)
            return recovered

    token = secrets.token_hex(12)
    _write_token_file(token)
    return token


# ---------------------------------------------------------------------------
# Sibling-checkout scan & token unification (--fix, I3, 2026-12-27)
# ---------------------------------------------------------------------------
# The recurring operator failure: several checkout folders on one machine,
# each with its own bridge.token; the plugin installed by folder A polls
# folder B's bridge and 401s forever. `setup.py --fix` finds the sibling
# checkouts, reports each one's token by fingerprint only (never the token
# itself), and copies THIS folder's token into the siblings that differ,
# so any folder's bridge accepts the one installed plugin. Bounded scan:
# this folder's parent directory, ~/Downloads (two levels), and ~ itself.

def _is_checkout_dir(path: Path) -> bool:
    return (path / "ArenaBridge.lua").is_file() and (path / "server.py").is_file()


def _candidate_checkout_dirs() -> list:
    here = HERE.resolve()
    candidates = {}

    def _consider(path: Path):
        try:
            resolved = path.resolve()
        except OSError:
            return
        if resolved == here or str(resolved) in candidates:
            return
        if _is_checkout_dir(resolved):
            candidates[str(resolved)] = resolved

    def _children(directory: Path, depth: int):
        try:
            entries = [e for e in directory.iterdir() if e.is_dir()]
        except OSError:
            return
        for entry in entries:
            if entry.name.startswith("."):
                continue
            _consider(entry)
            if depth > 0:
                _children(entry, depth - 1)

    _children(here.parent, 0)
    _children(Path.home() / "Downloads", 1)
    _children(Path.home(), 0)
    return [candidates[key] for key in sorted(candidates)]


def scan_sibling_checkouts(expected_fingerprint=None) -> list:
    """Sibling checkouts with their bridge.token fingerprint (never the token).

    `matches` is True/False against `expected_fingerprint` when given
    (a missing token counts as not matching), else None.
    """
    rows = []
    for folder in _candidate_checkout_dirs():
        token_file = folder / "bridge.token"
        token = ""
        if token_file.is_file():
            try:
                token = token_file.read_text(encoding="utf-8").strip()
            except OSError:
                token = ""
        fingerprint = token_fingerprint(token) if token else None
        if expected_fingerprint:
            matches = fingerprint == expected_fingerprint
        else:
            matches = None
        rows.append({
            "path": str(folder),
            "tokenPresent": bool(token),
            "fingerprint": fingerprint,
            "matches": matches,
        })
    return rows


def fix_sibling_checkouts(token: str) -> list:
    """Unify sibling bridge.token files to `token`; report per-folder actions."""
    rows = scan_sibling_checkouts(expected_fingerprint=token_fingerprint(token))
    for row in rows:
        if row["matches"] is True:
            row["action"] = "already matches this folder"
            continue
        target = Path(row["path"]) / "bridge.token"
        try:
            target.write_text(token, encoding="utf-8")
            try:
                os.chmod(target, 0o600)
            except OSError:
                pass
            row["action"] = "bridge.token unified"
            row["fingerprint"] = token_fingerprint(token)
            row["matches"] = True
        except OSError as exc:
            row["action"] = f"write failed ({exc})"
    return rows


# ---------------------------------------------------------------------------
# Plugin Install & MCP Client Configuration Generator
# ---------------------------------------------------------------------------

def install_plugin(token: str, port: int, explicit_dir=None) -> bool:
    # v6.1.0 (P0-S5): fail loudly instead of baking a credential the server
    # refuses. `TokenStore.authenticate` rejects PLACEHOLDER_TOKEN, so a plugin
    # shipped with it can only ever 401 — a confusing dead end for the operator.
    if not token or str(token).strip() == PLACEHOLDER_TOKEN:
        say("  refusing to bake the demo placeholder token into the plugin.", RED)
        say("  Run `python3 setup.py --rotate` to mint a real secret into bridge.token.", YELLOW)
        raise SystemExit(2)
    source = PLUGIN_SRC.read_text(encoding="utf-8")
    source = re.sub(
        r'local BRIDGE_URL = "[^"]*"',
        f'local BRIDGE_URL = "http://localhost:{port}"',
        source,
        count=1,
    )
    source = re.sub(
        r'local BRIDGE_TOKEN = "[^"]*"',
        f'local BRIDGE_TOKEN = "{token}"',
        source,
        count=1,
    )
    baked = BAKED_TOKEN_RE.search(source)
    if not baked or baked.group(1) != token:
        raise SystemExit("internal error: the plugin token substitution did not take effect")

    target_dir = Path(explicit_dir) if explicit_dir else plugins_dir()
    if target_dir:
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            target = target_dir / "ArenaBridge.lua"
            target.write_text(source, encoding="utf-8")
            say(f"  plugin v8.6.5 installed -> {target}", GREEN)
            return True
        except OSError as exc:
            say(f"  could not write to {target_dir} ({exc})", YELLOW)

    DIST.mkdir(exist_ok=True)
    target = DIST / "ArenaBridge.lua"
    target.write_text(source, encoding="utf-8")
    say(f"  plugin v8.6.5 written -> {target}", YELLOW)
    say("  copy it into Studio's plugins folder:", YELLOW)
    say("    Studio -> Plugins tab -> Plugins Folder", DIM)
    return False


def build_mcp_json_config(
    port: int,
    read_only: bool = False,
    transport: str = "stdio",
    public_url: str = None,
    token: str = None,
) -> dict:
    server_key = "roblox-studio-inspector" if read_only else "roblox-studio"
    if (transport or "stdio").lower() == "http":
        base = (public_url or f"http://127.0.0.1:{port}").rstrip("/")
        entry = {
            "type": "http",
            "url": f"{base}/mcp",
        }
        if token:
            entry["headers"] = {"Authorization": f"Bearer {token}"}
        return {"mcpServers": {server_key: entry}}

    mcp_script = str((HERE / "mcp_server.py").resolve())
    py_exe = sys.executable or "python"
    args = [mcp_script, "--auto-install-plugin", "--port", str(port)]
    if read_only:
        args.append("--read-only")
    return {
        "mcpServers": {
            server_key: {
                "command": py_exe,
                "args": args,
                "env": {
                    "BRIDGE_URL": f"http://127.0.0.1:{port}",
                },
            }
        }
    }


def build_vscode_mcp_config(
    port: int,
    read_only: bool = False,
    transport: str = "stdio",
    public_url: str = None,
    token: str = None,
) -> dict:
    """VS Code's native dialect (.vscode/mcp.json): top-level "servers" with a
    typed entry per server. Current VS Code prefers the portable root
    .mcp.json ("mcpServers") and still reads this file; older VS Code reads
    only this one — so --write-mcp emits both."""
    server_key = "roblox-studio-inspector" if read_only else "roblox-studio"
    if (transport or "stdio").lower() == "http":
        base = (public_url or f"http://127.0.0.1:{port}").rstrip("/")
        entry = {"type": "http", "url": f"{base}/mcp"}
        if token:
            entry["headers"] = {"Authorization": f"Bearer {token}"}
        return {"servers": {server_key: entry}}
    portable = build_mcp_json_config(port=port, read_only=read_only,
                                     transport="stdio")["mcpServers"][server_key]
    entry = {"type": "stdio", "command": portable["command"],
             "args": portable["args"], "env": portable.get("env", {})}
    return {"servers": {server_key: entry}}


def _merge_servers_file(dest_file: Path, top_key: str, servers: dict) -> Path:
    existing = {}
    if dest_file.is_file():
        try:
            existing = json.loads(dest_file.read_text(encoding="utf-8"))
        except Exception:
            existing = {}
    existing.setdefault(top_key, {}).update(servers)
    dest_file.parent.mkdir(parents=True, exist_ok=True)
    dest_file.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
    return dest_file


def write_mcp_config(
    dest_path: Path,
    port: int,
    read_only: bool = False,
    transport: str = "stdio",
    public_url: str = None,
    token: str = None,
) -> Path:
    cfg = build_mcp_json_config(
        port=port,
        read_only=read_only,
        transport=transport,
        public_url=public_url,
        token=token,
    )
    is_dir = dest_path.is_dir()
    dest_file = dest_path / ".mcp.json" if is_dir else dest_path
    _merge_servers_file(dest_file, "mcpServers", cfg["mcpServers"])
    say(f"  MCP config written -> {dest_file}", GREEN)
    if is_dir:
        # Same server, VS Code's native dialect, so every VS Code version
        # (and Copilot Agent mode) finds it without hand-editing JSON.
        vscode_cfg = build_vscode_mcp_config(
            port=port, read_only=read_only, transport=transport,
            public_url=public_url, token=token,
        )
        vscode_file = _merge_servers_file(
            dest_path / ".vscode" / "mcp.json", "servers", vscode_cfg["servers"])
        say(f"  VS Code MCP config written -> {vscode_file}", GREEN)
    return dest_file


# ---------------------------------------------------------------------------
# Process Spawning & Tunnel Discovery
# ---------------------------------------------------------------------------

def find_binary(name: str):
    found = shutil.which(name)
    if found:
        return found
    if platform.system() != "Windows":
        return None

    exe = f"{name}.exe"
    candidates = []
    for var in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
        base = os.environ.get(var)
        if base:
            candidates.append(Path(base) / name / exe)
            candidates.append(Path(base) / "Cloudflare" / name / exe)
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(Path(local) / "Microsoft" / "WinGet" / "Links" / exe)
        candidates.append(Path(local) / "Microsoft" / "WindowsApps" / exe)
    for path in candidates:
        if path.exists():
            return str(path)

    for var in ("ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(var)
        if not base:
            continue
        try:
            for child in Path(base).iterdir():
                if name in child.name.lower() or "cloudflare" in child.name.lower():
                    hit = child / exe
                    if hit.exists():
                        return str(hit)
        except OSError:
            pass
    return None


CHILDREN = []


def existing_bridge_on_port(port: int, timeout: float = 0.6):
    """Return the `/api/health` payload of a bridge already listening, else None.

    Starting a second bridge on one port does not fail cleanly on Windows: both
    binds succeed and the two processes race for every request, so the terminal
    ends up watching an older bridge (for example one without `--tunnel-name`)
    while the flags you just passed belong to a process that may never answer.
    """
    url = f"http://127.0.0.1:{int(port)}/api/health"
    try:
        request = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001 - "nothing answered" is the normal case
        return None
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        return None
    if not isinstance(payload.get("version"), str) or "mcp_tools" not in payload:
        return None
    return payload


def spawn(cmd, name: str, pattern=None, on_match=None):
    say(f"  starting {name}: {DIM}{' '.join(cmd)}{OFF}")
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    CHILDREN.append(proc)

    def pump():
        for line in proc.stdout:
            line = line.rstrip()
            if pattern and on_match:
                found = pattern.search(line)
                if found:
                    on_match(found.group(0))
            if line:
                print(f"{DIM}[{name}]{OFF} {line}", flush=True)

    threading.Thread(target=pump, daemon=True).start()
    return proc


def shutdown(*_):
    say("\nshutting down…", YELLOW)
    for proc in CHILDREN:
        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
    time.sleep(0.6)
    for proc in CHILDREN:
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
    sys.exit(0)


# ---------------------------------------------------------------------------

def describe_launch(server_cmd, supervised_tunnel: bool, tunnel_flavor: str,
                    public_url: str, port: int, tunnel_protocol: str = "auto"):
    """The `--dry-run` plan, as (line, colour) pairs — also unit-tested directly."""
    tunnel_state = (
        f"supervised {tunnel_flavor} (protocol={tunnel_protocol})" if supervised_tunnel
        else (f"external {public_url}" if public_url
              else "not requested (add --tunnel or --public-url)")
    )
    return [
        ("  Dry run — nothing was started.", BOLD),
        (f"    server   : {' '.join(server_cmd)}", DIM),
        (f"    tunnel   : {tunnel_state}", DIM),
        (f"    dashboard: http://127.0.0.1:{port}", DIM),
        ("    A local dashboard authenticates itself; a tunnel/LAN page needs the token above.", DIM),
    ]


def tunnel_pending_message(info: dict) -> str:
    """Explain why a managed URL is still hidden without printing the candidate."""
    status = info if isinstance(info, dict) else {}
    state = str(status.get("state") or "starting")
    if status.get("lastErrorCode") == "rate_limited":
        retry = status.get("retryInSeconds")
        cooldown = f" Next attempt in about {int(retry)} s." if isinstance(retry, (int, float)) else ""
        return (
            f"Tunnel: {state} — Cloudflare rate-limited quick-tunnel provisioning "
            f"(HTTP 429). Retrying automatically with escalating cooldowns; avoid "
            f"repeated restarts.{cooldown}"
        )
    if status.get("lastErrorCode") == "startup_stalled":
        return (
            f"Tunnel: {state} — cloudflared did not answer its quick-tunnel "
            "provisioning request in time. The supervisor is restarting it and "
            "falling back to HTTP/2. For a stable endpoint, use a named tunnel."
        )
    # "Connected but withheld" is not "no hostname configured". A named tunnel with
    # --tunnel-name goes online before its public /api/health check passes, and in
    # that window there is no publicUrl yet — the old ordering matched this branch
    # and told an operator who *did* pass a hostname to go and pass one.
    health = status.get("health") if isinstance(status.get("health"), dict) else {}
    known_hostname = bool(status.get("name") or status.get("namedPublicUrl")
                          or status.get("urlVerificationPending"))
    if status.get("urlVerificationPending"):
        version = str(status.get("version") or "current")
        detail = health.get("detail")
        hint = (
            " If the hostname came from --tunnel-name, that exact hostname needs a Public "
            "Hostname route in Cloudflare (Networks -> Tunnels -> your tunnel) pointing at "
            "http://127.0.0.1:<port>; a placeholder such as mcp.example.com will never verify."
        )
        if detail and health.get("probes"):
            return (
                f"Tunnel URL withheld until public /api/health confirms bridge v{version}; "
                f"latest check: {str(detail)[:160]}." + hint
            )
        return (
            f"Tunnel URL detected; withholding it until public /api/health confirms bridge "
            f"v{version}." + hint
        )
    if status.get("lastErrorCode") == "named_no_url" or (
        status.get("named")
        and state in ("online", "degraded")
        and not status.get("publicUrl")
        and not known_hostname
    ):
        return (
            f"Tunnel: {state} — named Cloudflare tunnel is connected, but no public "
            "hostname is configured, so the bridge cannot advertise or probe a URL. "
            "Pass --tunnel-name <hostname> and restart; if you meant a random quick "
            "tunnel, clear TUNNEL_TOKEN in this shell and restart."
        )
    return f"Tunnel: {state} — no public URL yet (this can take a few seconds)."


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=8077)
    ap.add_argument("--frame-ancestors", default=os.environ.get("BRIDGE_FRAME_ANCESTORS", ""),
                    help="Comma-separated origins allowed to embed the Control Center / chat in "
                         "an iframe. Needed for hosted previews, which show the app framed; "
                         "default is not framable at all.")
    ap.add_argument("--tunnel", action="store_true", help="Expose bridge + /mcp via a supervised cloudflared/ngrok tunnel")
    ap.add_argument("--tunnel-flavor", default="auto", choices=["auto", "cloudflared", "ngrok"],
                    help="Tunnel provider (default: auto-detect)")
    ap.add_argument("--tunnel-protocol", default=os.environ.get("BRIDGE_TUNNEL_PROTOCOL", "auto"),
                    choices=["auto", "http2", "quic"],
                    help="Cloudflare tunnel edge transport (auto falls back from quic to http2 when UDP is blocked)")
    ap.add_argument("--tunnel-token", default=os.environ.get("TUNNEL_TOKEN"),
                    help="Cloudflare named-tunnel token (stable hostname instead of a random quick-tunnel URL); may come from TUNNEL_TOKEN")
    ap.add_argument("--tunnel-name", default=None,
                    help="Display-only label for a named tunnel; routing still comes from Cloudflare ingress")
    ap.add_argument("--public-url", default=None,
                    help="Report a tunnel URL you already run yourself (bridge will not manage it)")
    ap.add_argument("--install-only", action="store_true", help="Install plugin (and optional --write-mcp) then exit")
    ap.add_argument("--rotate", action="store_true", help="Mint a fresh shared secret token")
    ap.add_argument("--fix", action="store_true",
                    help="Scan sibling checkouts, unify their bridge.token with this folder's, install plugin, then exit")
    ap.add_argument("--read-only", action="store_true", help="Run server & MCP in Read-Only Inspector mode")
    ap.add_argument("--dry-run", action="store_true",
                    help="Print the resolved launch plan (token, server command, tunnel intent) and exit without starting")
    ap.add_argument("--place-id", type=int, default=None, help="Optional PlaceId write guard")
    ap.add_argument("--plugins-dir", default=None, help="Explicit Studio Plugins folder override")
    ap.add_argument(
        "--write-mcp",
        nargs="?",
        const=".",
        default=None,
        help="Write MCP client config (.mcp.json) into directory or file path",
    )
    ap.add_argument(
        "--mcp-transport",
        default="stdio",
        choices=["stdio", "http"],
        help="Transport written by --write-mcp (stdio spawns mcp_server.py; http writes Streamable HTTP URL + Bearer header)",
    )
    args = ap.parse_args()

    signal.signal(signal.SIGINT, shutdown)

    say(f"\n{BOLD}Arena <-> Roblox Studio MCP Bridge v8.6.5{OFF}")
    token = get_token(rotate=args.rotate, explicit_dir=args.plugins_dir, preferred_port=args.port)
    say(f"  token: {CYAN}{token}{OFF}  {DIM}(stored in bridge.token){OFF}")

    if args.fix:
        say(f"  scanning sibling checkouts near {HERE}...", DIM)
        rows = fix_sibling_checkouts(token)
        if not rows:
            say("  no sibling checkouts found (parent folder, ~/Downloads, ~).", YELLOW)
        for row in rows:
            shown = row["fingerprint"] or "(no bridge.token yet)"
            say(f"  {row['path']}\n    fingerprint {shown} -> {row['action']}", DIM if row["matches"] else YELLOW)

    install_plugin(token, args.port, args.plugins_dir)

    if args.write_mcp is not None:
        write_mcp_config(
            Path(args.write_mcp).resolve(),
            port=args.port,
            read_only=args.read_only,
            transport=args.mcp_transport,
            public_url=args.public_url,
            token=token if args.mcp_transport == "http" else None,
        )

    if args.install_only or args.fix:
        if args.fix:
            say("Sibling bridge.token files are unified with this folder. Restart the bridge and Studio once.", GREEN)
        say("\nPlugin v8.6.5 installed. Restart Roblox Studio once if updating or rotating token.", GREEN)
        say(f"MCP stdio command:  python \"{HERE / 'mcp_server.py'}\"\n", DIM)
        return

    server_cmd = [
        sys.executable,
        str(HERE / "server.py"),
        "--port",
        str(args.port),
        "--token",
        token,
    ]
    if args.read_only:
        server_cmd.append("--read-only")
    if getattr(args, "frame_ancestors", None):
        server_cmd.extend(["--frame-ancestors", args.frame_ancestors])
    if args.place_id is not None:
        server_cmd.extend(["--place-id", str(args.place_id)])

    supervised_tunnel = bool(args.tunnel) and not args.public_url
    if supervised_tunnel:
        import shutil as _shutil
        have_cloudflared = _shutil.which("cloudflared") is not None
        have_account_ngrok = _shutil.which("ngrok") is not None
        flavor = args.tunnel_flavor
        wanted = ["cloudflared", "ngrok"] if flavor == "auto" else [flavor]
        found = {"cloudflared": have_cloudflared, "ngrok": have_account_ngrok}
        if not any(found.get(w) for w in wanted):
            say("\n  Tunnel requested, but no tunnel binary is on PATH.", YELLOW)
            say(f"    looked for: {', '.join(wanted)}", DIM)
            say("    cloudflared: winget install --id Cloudflare.cloudflared", DIM)
            say("    ngrok:       winget install --id Ngrok.Ngrok", DIM)
            say("    The bridge still starts and serves 127.0.0.1 — no public URL will appear.", DIM)
            installed_other = [w for w in ("cloudflared", "ngrok") if found.get(w) and w not in wanted]
            if installed_other:
                say(f"    {installed_other[0]} IS on PATH: drop --tunnel-flavor {flavor} to use it.", YELLOW)
            say("    Installed one just now? Open a NEW terminal: winget updates PATH for new", DIM)
            say("    windows only, and this one still has the old PATH.", DIM)
        else:
            say(f"\n  Tunnel: starting supervised {', '.join(w for w in wanted if found.get(w))} tunnel…", GREEN)
            if args.tunnel_token and have_cloudflared:
                say("    Named Cloudflare tunnel token configured (value hidden); "
                    "this will not print a random quick-tunnel URL.", DIM)
                if not (args.tunnel_name or os.environ.get("BRIDGE_TUNNEL_NAME")):
                    say("    No --tunnel-name hostname configured yet — pass --tunnel-name <hostname>, "
                        "or clear TUNNEL_TOKEN for a quick tunnel.", YELLOW)
    if args.tunnel:
        server_cmd.append("--tunnel")
        server_cmd.extend(["--tunnel-flavor", args.tunnel_flavor])
        server_cmd.extend(["--tunnel-protocol", args.tunnel_protocol])
        if args.tunnel_token:
            # Pass the named-tunnel credential through the environment, not argv.
            os.environ["TUNNEL_TOKEN"] = args.tunnel_token
        if args.tunnel_name:
            server_cmd.extend(["--tunnel-name", args.tunnel_name])
    if args.public_url:
        server_cmd.extend(["--public-url", args.public_url])

    if args.dry_run:
        print()
        for line, color in describe_launch(server_cmd, supervised_tunnel, args.tunnel_flavor,
                                           args.public_url, args.port, args.tunnel_protocol):
            say(line, color)
        return 0

    running = existing_bridge_on_port(args.port)
    if running:
        say("", "")
        say(f"  Port {args.port} is already served by a running bridge "
            f"(v{running.get('version')}).", YELLOW)
        say("  Refusing to start a second one: a second bridge on the same port splits", DIM)
        say("  every request between two processes, and on Windows both binds succeed", DIM)
        say("  silently, so the flags you pass now may not be the ones answering.", DIM)
        say("  Stop that bridge (Ctrl+C in its window) and re-run, or use another port:", DIM)
        say(f"    python setup.py --port {args.port + 1} --tunnel ...", DIM)
        return 2

    spawn(server_cmd, "bridge")
    time.sleep(0.8)

    if args.public_url:
        say("\n" + "=" * 70, GREEN)
        say("  Public URL (externally managed tunnel):", BOLD)
        say(f"    URL:      {args.public_url}", CYAN)
        say(f"    MCP URL:  {args.public_url}/mcp", CYAN)
        say(f"    TOKEN:    {token}", CYAN)
        say("=" * 70, GREEN)
    elif supervised_tunnel:
        def watch_tunnel():
            import urllib.request
            announced = None
            unavailable_reported = False
            pending_reported = False
            rate_limit_reported = False
            named_no_url_reported = False
            url = f"http://127.0.0.1:{args.port}/api/tunnel"
            # A poll that can only ever `continue` is another silent failure: a
            # bridge that refuses this token (or never finished booting) would look
            # exactly like a tunnel that is merely slow.
            failures = 0
            last_reason = None
            while True:
                time.sleep(2.0)
                try:
                    req = urllib.request.Request(url, headers={"X-Arena-Token": token})
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        info = json.loads(resp.read().decode("utf-8"))
                    failures = 0
                except urllib.error.HTTPError as exc:
                    if exc.code in (401, 403) and not pending_reported:
                        pending_reported = True
                        say(f"\n  Cannot read tunnel status: the bridge refused this token "
                            f"(HTTP {exc.code}).", YELLOW)
                        say("    The bridge and this script disagree about the credential; "
                            "re-run `python setup.py --rotate`.", DIM)
                    continue
                except Exception as exc:      # noqa: BLE001 - keep polling, but say something
                    failures += 1
                    reason = type(exc).__name__
                    if failures == 5 and reason != last_reason and not pending_reported:
                        pending_reported = True
                        last_reason = reason
                        say(f"\n  Still cannot read tunnel status after 10 s ({reason}).", YELLOW)
                        say(f"    {url} — is the bridge still starting? It keeps running "
                            "locally either way.", DIM)
                    continue
                state = info.get("state")
                public = info.get("publicUrl")
                if public and public != announced:
                    announced = public
                    if args.write_mcp is not None and args.mcp_transport == "http":
                        try:
                            write_mcp_config(
                                Path(args.write_mcp).resolve(), port=args.port,
                                read_only=args.read_only, transport=args.mcp_transport,
                                public_url=public, token=token,
                            )
                            say("  HTTP MCP configuration refreshed with the live tunnel URL.", GREEN)
                        except OSError as exc:
                            say(f"  Could not refresh HTTP MCP configuration: {exc}", YELLOW)
                    print()
                    say("=" * 70, GREEN)
                    say("  Tunnel is live — paste these lines to Arena (or any MCP client):", BOLD)
                    say(f"    URL:      {public}", CYAN)
                    say(f"    MCP URL:  {public}/mcp", CYAN)
                    say(f"    TOKEN:    {token}", CYAN)
                    say("  The supervisor auto-restarts the tunnel and re-prints a new URL if it changes.", DIM)
                    say("=" * 70, GREEN)
                    if info.get("quickTunnel"):
                        # Cloudflare documents these limits; the bridge surfaces them
                        # because "the URL answers" is not the same as "streaming works".
                        say("  Quick Tunnel limits: no Server-Sent Events, 200 in-flight "
                            "requests, no uptime guarantee.", YELLOW)
                        say("    Plain request/response MCP calls work. MCP stream responses, "
                            "/api/events and chat live updates need a named tunnel:", DIM)
                        say("    re-run with --tunnel-token <token> --tunnel-name <hostname>.", DIM)
                    print()
                if state in ("error", "blocked") and not unavailable_reported:
                    unavailable_reported = True
                    say(f"\n  Tunnel could not start (state={state}):", YELLOW)
                    say(f"    {info.get('lastError') or 'no error reported'}", DIM)
                    for line in (info.get("logTail") or [])[-4:]:
                        say(f"    {line}", DIM)
                    if info.get("remedy"):
                        say(f"  Fix: {info['remedy']}", YELLOW)
                    say("  The bridge keeps running locally on 127.0.0.1.", DIM)
                if info.get("lastErrorCode") == "rate_limited" and not rate_limit_reported:
                    rate_limit_reported = True
                    say("\n  " + tunnel_pending_message(info), YELLOW)
                    if info.get("remedy"):
                        say(f"  Fix: {info['remedy']}", YELLOW)
                    say("  The bridge keeps running locally on 127.0.0.1; no restart is needed.", DIM)
                if info.get("lastErrorCode") == "named_no_url" and not named_no_url_reported:
                    named_no_url_reported = True
                    pending_reported = True
                    say("\n  " + tunnel_pending_message(info), YELLOW)
                    if info.get("remedy"):
                        say(f"  Fix: {info['remedy']}", YELLOW)
                    say(f"    binary:  {info.get('binary') or 'not found on PATH'}", DIM)
                    for line in (info.get("logTail") or [])[-3:]:
                        say(f"    {line}", DIM)
                    say("  The bridge keeps running locally on 127.0.0.1.", DIM)
                # A supervisor that is neither online nor failed is still worth
                # reporting: silence here is what made "the cloudflare link does
                # not show up anymore" impossible to diagnose from the terminal.
                if (not public and state not in ("error", "blocked", "unavailable")
                        and info.get("lastErrorCode") != "rate_limited" and not pending_reported):
                    pending_reported = True
                    say("\n  " + tunnel_pending_message(info), YELLOW)
                    say(f"    binary:  {info.get('binary') or 'not found on PATH'}", DIM)
                    for line in (info.get("logTail") or [])[-3:]:
                        say(f"    {line}", DIM)
                if state == "unavailable" and not unavailable_reported:
                    unavailable_reported = True
                    say("\n  No tunnel binary found. Install one of:", YELLOW)
                    for hint in (info.get("installHints") or []):
                        say(f"    {hint}", DIM)
                    say(f"  Or expose manually with:  ngrok http {args.port}", DIM)
                    say("  The bridge keeps running locally on 127.0.0.1.", DIM)

        threading.Thread(target=watch_tunnel, daemon=True).start()

    if not args.tunnel and not args.public_url:
        print()
        say("  Tunnel: not requested — this run is local only (no public URL).", YELLOW)
        say("    Add --tunnel to publish it (needs cloudflared or ngrok),", DIM)
        say("    or --public-url https://your-host to report a tunnel you run yourself.", DIM)

    print()
    say(f"  Web Dashboard:       http://127.0.0.1:{args.port}", GREEN)
    if args.tunnel or args.public_url:
        say(f"    (opened from a tunnel/LAN address? paste this token when the console asks: {token})", DIM)
    say(f"  MCP Streamable HTTP: http://127.0.0.1:{args.port}/mcp  (Bearer {token})", GREEN)
    say(f"  MCP stdio server:    python \"{HERE / 'mcp_server.py'}\"", GREEN)
    say("  CLI quick check:     .\\ab.ps1 ping", DIM)
    say("\n  Studio auto-connects on place load (restart Studio once if newly installed).", BOLD)
    say("  Press Ctrl+C to stop.\n", DIM)

    while True:
        time.sleep(1)
        for proc in CHILDREN:
            if proc.poll() is not None:
                say(f"child process exited with code {proc.returncode}", RED)
                shutdown()


if __name__ == "__main__":
    main()
