#!/usr/bin/env python3
"""sandbox_up.py — one command for a virtual Roblox Studio sandbox.

Starts `server.py` on loopback with a token of its own, then attaches N
`mock_studio.py` peers, so an agent or a CI job gets the whole MCP surface (103
tools, resources, prompts, agent bus, job queue) with no Roblox install, no
tunnel and no network egress.

    python3 sandbox_up.py                    # up, foreground, Ctrl+C stops it
    python3 sandbox_up.py --detach           # up, print the endpoints, exit
    python3 sandbox_up.py status             # probe the running sandbox
    python3 sandbox_up.py down               # stop everything it started
    python3 sandbox_up.py env                # export BRIDGE_URL / BRIDGE_TOKEN
    python3 sandbox_up.py config             # MCP client JSON for this sandbox

Design notes, because they are the difference between a toy and a sandbox:

  * Loopback only by default. `--host 0.0.0.0` needs `--allow-exposed` and still
    prints the same warning `server.py` does: a bridge on every interface is an
    open admin surface unless a token and a firewall are in front of it.
  * The token is minted here (32 random bytes, file mode 0600) and passed with
    `--token`, so no `bridge.token` appears in the repo and two sandboxes on one
    machine never share a credential.
  * State (job queue, bus, audit chain, usage meters) lives under
    `bridge_state/sandbox/`, which `.gitignore` already covers. `down` removes
    the session file, never the logs.
  * `status` exits 0 only when the bridge answers *and* a peer is attached, so
    CI can wait on it without parsing prose.

The peers are the mock Studio from `mock_studio.py`: a stateful DataModel, script
CRUD, hashes, undo stack, playtest lifecycle. It returns canned tool results and
does not execute Luau — it is a harness for the bridge and the agent loop, not a
truth source for gameplay. Use a real Studio peer when the answer must be real.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = int(os.environ.get("SANDBOX_PORT") or 8077)
LOOPBACK = {"127.0.0.1", "localhost", "::1"}


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #

def _read_token(path: Path, rotate: bool = False) -> str:
    """Reuse the sandbox token across restarts so a saved .mcp.json keeps working."""
    if path.is_file() and not rotate:
        token = path.read_text(encoding="utf-8").strip()
        if token:
            return token
    path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    path.write_text(token + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass  # Windows and some filesystems have no POSIX modes; not fatal
    return token


def _request(url: str, token: str, timeout: float = 5.0) -> dict:
    req = urllib.request.Request(url)
    if token:
        req.add_header("X-Arena-Token", token)
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - loopback only
        raw = resp.read().decode("utf-8")
    return json.loads(raw) if raw else {}


def _port_free(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex((host, port)) != 0


def _pid_matches(pid: int, needle: str) -> bool:
    """True when `pid` is alive and its command line mentions `needle`.

    Guards `down` against killing a recycled PID after a reboot: the session file
    can outlive the processes it names.
    """
    if pid <= 0:
        return False
    proc = Path(f"/proc/{pid}/cmdline")
    if proc.exists():
        try:
            return needle in proc.read_bytes().decode("utf-8", "replace")
        except OSError:
            return False
    try:
        out = subprocess.run(["ps", "-o", "command=", "-p", str(pid)],
                             capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return False
    return needle in out.stdout


def _stop_pid(pid: int, needle: str, timeout: float = 8.0) -> bool:
    if not _pid_matches(pid, needle):
        return False
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(os.getpgid(pid), sig)
        except (ProcessLookupError, PermissionError):
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                return True
        deadline = time.time() + timeout
        while time.time() < deadline:
            if not _pid_matches(pid, needle):
                return True
            time.sleep(0.1)
    return not _pid_matches(pid, needle)


# --------------------------------------------------------------------------- #
# session file
# --------------------------------------------------------------------------- #

def _paths(state_dir: Path) -> dict:
    return {
        "session": state_dir / "sandbox.json",
        "token": state_dir / "sandbox.token",
        "logs": state_dir / "logs",
        "server": state_dir / "logs" / "server.log",
    }


def _write_session(state_dir: Path, session: dict) -> Path:
    path = _paths(state_dir)["session"]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(session, indent=2), encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def _read_session(state_dir: Path) -> dict:
    path = _paths(state_dir)["session"]
    if not path.is_file():
        raise SystemExit(f"no sandbox session at {path} — run `python3 sandbox_up.py` first")
    return json.loads(path.read_text(encoding="utf-8"))


def _session_alive(session: dict) -> bool:
    return _pid_matches(int(session.get("serverPid") or 0), "server.py")


# --------------------------------------------------------------------------- #
# up / down
# --------------------------------------------------------------------------- #

def _spawn(cmd: list, log_path: Path, env: dict) -> subprocess.Popen:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(log_path, "ab", buffering=0)  # noqa: SIM115 - handed to the child for its lifetime
    handle.write(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')} {' '.join(cmd)}\n".encode())
    return subprocess.Popen(  # noqa: S603 - argv is built here, never a shell string
        cmd, cwd=str(HERE), env=env, stdout=handle, stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL, start_new_session=True,
    )


def _wait_healthy(url: str, token: str, timeout: float) -> dict:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            health = _request(f"{url}/api/health", token, timeout=2.0)
            if health.get("ok"):
                return health
            last = health
        except (urllib.error.URLError, OSError, ValueError) as exc:
            last = exc
        time.sleep(0.2)
    raise SystemExit(f"bridge did not become healthy within {timeout:.0f}s at {url}: {last}")


def _wait_peer(url: str, token: str, timeout: float, need: int, log_dir: Path) -> dict:
    deadline = time.time() + timeout
    state = {}
    while time.time() < deadline:
        state = _request(f"{url}/api/state", token, timeout=3.0)
        if len(state.get("peers") or []) >= need:
            return state
        time.sleep(0.25)
    raise SystemExit(f"{need} mock peer(s) did not attach within {timeout:.0f}s — see {log_dir}")


def up(args) -> int:
    state_dir = Path(args.state_dir).expanduser().resolve()
    paths = _paths(state_dir)
    exposed = args.host not in LOOPBACK

    if exposed and not args.allow_exposed:
        print("refusing to bind a non-loopback address without --allow-exposed.\n"
              "A bridge on 0.0.0.0 is open admin to anyone who can route to it; publish it "
              "through `setup.py --tunnel` instead, or pass the flag deliberately.", file=sys.stderr)
        return 2

    if paths["session"].is_file():
        old = _read_session(state_dir)
        if _session_alive(old):
            print(f"a sandbox is already running at {old.get('url')} "
                  f"(pid {old.get('serverPid')}). Use `status`, `down`, or `--force`.", file=sys.stderr)
            return 1
        paths["session"].unlink()  # stale session from a reboot or a crash

    token_path = Path(args.token_file).expanduser() if args.token_file else paths["token"]
    token = _read_token(token_path, rotate=args.rotate)
    port = args.port
    if port and port != 0 and not _port_free(DEFAULT_HOST if not exposed else "0.0.0.0", port):
        print(f"port {port} is already in use — pass --port 0 for an ephemeral port, "
              f"or stop whatever owns it.", file=sys.stderr)
        return 1

    env = dict(os.environ, PYTHONUNBUFFERED="1")
    # `--token=VALUE`, not `--token VALUE`: a token_urlsafe secret can begin with
    # "-", which argparse would read as a flag and reject.
    server_cmd = [sys.executable, "-B", "server.py",
                  "--port", str(port), "--host", args.host,
                  f"--token={token}", "--state-dir", str(state_dir)]
    if args.read_only:
        server_cmd.append("--read-only")
    if args.require_confirm != "off":
        server_cmd += ["--require-confirm", args.require_confirm]

    server = _spawn(server_cmd, paths["server"], env)
    mocks: list = []
    try:
        bound = port
        if port == 0:
            # `server.py` prints `listening on host:PORT` once it is bound; read it back
            # instead of guessing, so an ephemeral sandbox is still addressable.
            deadline = time.time() + 15
            while time.time() < deadline and bound == 0:
                if paths["server"].is_file():
                    log_text = paths["server"].read_text(encoding="utf-8", errors="replace")
                    match = re.search(r"listening on \S+:(\d+)", log_text)
                    if match:
                        bound = int(match.group(1))
                if bound == 0:
                    if server.poll() is not None:
                        raise SystemExit(f"server.py exited with {server.returncode}; see {paths['server']}")
                    time.sleep(0.2)
            if bound == 0:
                raise SystemExit(f"could not learn the bound port; see {paths['server']}")
        url = f"http://{DEFAULT_HOST}:{bound}"
        _wait_healthy(url, token, args.startup_timeout)

        for index in range(args.peers):
            mock_env = dict(env, BRIDGE_URL=url, BRIDGE_TOKEN=token,
                            MOCK_PEER_ID=f"edit-sandbox{index + 1:02d}",
                            MOCK_PLACE=args.place)
            mocks.append(_spawn([sys.executable, "-B", "mock_studio.py"],
                                paths["logs"] / f"mock-{index + 1}.log", mock_env))

        state = _wait_peer(url, token, args.startup_timeout, args.peers, paths["logs"]) if args.peers else {}

        session = {
            "url": url,
            "mcp": f"{url}/mcp",
            "host": args.host,
            "port": bound,
            "tokenFile": str(token_path),
            "stateDir": str(state_dir),
            "logDir": str(paths["logs"]),
            "serverPid": server.pid,
            "mockPids": [p.pid for p in mocks],
            "peers": [p.get("peerId") or p.get("id") for p in (state.get("peers") or [])],
            "readOnly": bool(args.read_only),
            "place": args.place,
            "startedAt": time.time(),
        }
        _write_session(state_dir, session)

        if args.write_mcp:
            _write_mcp(Path(args.write_mcp).expanduser(), session, quiet=args.json)

        if args.json:
            print(json.dumps(session, indent=2))
        else:
            _print_ready(session, exposed)

        if args.detach:
            return 0

        return _supervise(session, server, mocks, state_dir)
    except BaseException:
        _stop_all({"serverPid": server.pid, "mockPids": [p.pid for p in mocks]}, state_dir, quiet=True)
        raise


def _print_ready(session: dict, exposed: bool) -> None:
    peers = ", ".join(p for p in session["peers"] if p) or "none"
    print(f"\nvirtual Studio sandbox ready — {session['url']}")
    print(f"  control center  {session['url']}/")
    print(f"  MCP (HTTP)      {session['mcp']}")
    print(f"  peers           {len(session['peers'])} ({peers})")
    print(f"  token           {session['tokenFile']}  (0600)")
    print(f"  state / logs    {session['stateDir']}  ·  {session['logDir']}")
    if exposed:
        print(f"  WARNING         bound to {session['host']}: every route is reachable from the network")
    print("\n  export BRIDGE_URL=%s" % session["url"])
    print("  export BRIDGE_TOKEN=$(cat %s)" % session["tokenFile"])
    print("  python3 arena_studio.py health")
    if session.get("mcp"):
        print("\n  MCP config: python3 sandbox_up.py config")
    print("\n  Ctrl+C (or `python3 sandbox_up.py down`) stops it.\n")


def _write_mcp(dest: Path, session: dict, quiet: bool = False) -> None:
    if dest.is_dir():
        dest = dest / ".mcp.json"
    cfg = {
        "mcpServers": {
            "roblox-sandbox": {
                "type": "http",
                "url": session["mcp"],
                "headers": {"Authorization": "Bearer "
                            + Path(session["tokenFile"]).read_text(encoding="utf-8").strip()},
            }
        }
    }
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(dest, 0o600)
    except OSError:
        pass
    if not quiet:
        print(f"  wrote MCP client config {dest} (contains the sandbox token, mode 0600)")


def _supervise(session: dict, server: subprocess.Popen, mocks: list, state_dir: Path) -> int:
    stopping = {"flag": False}

    def _signal(signum, frame):  # noqa: ARG001 - signal handler signature
        stopping["flag"] = True

    previous = {}
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            previous[sig] = signal.signal(sig, _signal)
        except (ValueError, OSError):
            pass  # not the main thread, or the platform refuses; Ctrl+C still reaches the child

    try:
        while not stopping["flag"]:
            if server.poll() is not None:
                print(f"server.py exited with {server.returncode}; see {session['logDir']}", file=sys.stderr)
                return 1
            time.sleep(0.5)
    finally:
        for sig, handler in previous.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass
    _stop_all(session, state_dir)
    return 0


def _stop_all(session: dict, state_dir: Path, quiet: bool = False) -> None:
    stopped = []
    for pid in list(session.get("mockPids") or []) + [session.get("serverPid")]:
        if pid and _stop_pid(int(pid), "mock_studio.py" if pid in (session.get("mockPids") or []) else "server.py"):
            stopped.append(pid)
    path = _paths(state_dir)["session"]
    if path.is_file():
        path.unlink()
    if not quiet:
        print(f"stopped {len(stopped)} process(es); logs kept in {_paths(state_dir)['logs']}")


def down(args) -> int:
    state_dir = Path(args.state_dir).expanduser().resolve()
    session = _read_session(state_dir)
    _stop_all(session, state_dir)
    return 0


# --------------------------------------------------------------------------- #
# status / env / config
# --------------------------------------------------------------------------- #

def _probe(session: dict) -> dict:
    token = Path(session["tokenFile"]).read_text(encoding="utf-8").strip()
    out = {"ok": False, "url": session.get("url"), "mcp": session.get("mcp"),
           "studioConnected": False, "peers": [], "readOnly": session.get("readOnly"),
           "tokenFile": session.get("tokenFile"), "stateDir": session.get("stateDir")}
    try:
        health = _request(f"{session['url']}/api/health", token, timeout=3.0)
        out.update(ok=bool(health.get("ok")), studioConnected=bool(health.get("studio_connected")),
                   jobs=health.get("jobs"), queued=health.get("queued"), version=health.get("version"))
        state = _request(f"{session['url']}/api/state", token, timeout=3.0)
        out["peers"] = state.get("peers") or []
        out["queued"] = state.get("queued", out.get("queued"))
        # `/api/health` carries the job counters; `/api/state` carries peers and
        # history. Neither endpoint alone is the whole picture.
        out["recent"] = len(state.get("recent") or [])
    except (urllib.error.URLError, OSError, ValueError) as exc:
        out["error"] = str(exc)
    return out


def status(args) -> int:
    state_dir = Path(args.state_dir).expanduser().resolve()
    session = _read_session(state_dir)
    probe = _probe(session)
    if args.json:
        print(json.dumps(probe, indent=2))
    else:
        print(f"sandbox   {probe['url']}  ({'up' if probe['ok'] else 'down'})")
        print(f"studio    {'connected' if probe['studioConnected'] else 'no peer'}")
        for peer in probe["peers"]:
            print(f"  - {peer.get('peerId')}  dm={peer.get('dm')}  place={peer.get('place')}")
        if probe.get("error"):
            print(f"error     {probe['error']}")
        print(f"jobs      {probe.get('jobs', 0)} total, {probe.get('queued', 0)} queued, "
              f"{probe.get('recent', 0)} recent")
    return 0 if probe["ok"] and (probe["studioConnected"] or not session.get("peers")) else 1


def env_cmd(args) -> int:
    session = _read_session(Path(args.state_dir).expanduser().resolve())
    token = Path(session["tokenFile"]).read_text(encoding="utf-8").strip()
    if args.json:
        print(json.dumps({"BRIDGE_URL": session["url"], "BRIDGE_TOKEN": token}, indent=2))
    else:
        print(f"export BRIDGE_URL={session['url']}")
        print(f"export BRIDGE_TOKEN={token}")
    return 0


def config_cmd(args) -> int:
    session = _read_session(Path(args.state_dir).expanduser().resolve())
    token = Path(session["tokenFile"]).read_text(encoding="utf-8").strip()
    http_cfg = {"mcpServers": {"roblox-sandbox": {
        "type": "http", "url": session["mcp"],
        "headers": {"Authorization": f"Bearer {token}"}}}}
    stdio_cfg = {"mcpServers": {"roblox-sandbox": {
        "command": sys.executable,
        "args": [str(HERE / "mcp_server.py")],
        "env": {"BRIDGE_URL": session["url"], "BRIDGE_TOKEN": token}}}}
    print(json.dumps({"http": http_cfg, "stdio": stdio_cfg}, indent=2))
    return 0


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--state-dir", default=os.environ.get("SANDBOX_STATE_DIR")
                    or str(HERE / "bridge_state" / "sandbox"),
                    help="Sandbox state root (token, session file, logs, bridge state)")
    sub = ap.add_subparsers(dest="cmd")

    p_up = sub.add_parser("up", help="start the bridge and its mock peers (default)")
    _common_up(p_up)

    p_status = sub.add_parser("status", help="probe the running sandbox (exit 1 if not ready)")
    p_status.add_argument("--json", action="store_true")
    p_status.set_defaults(func=status)

    p_down = sub.add_parser("down", help="stop the server and every mock peer")
    p_down.set_defaults(func=down)

    p_env = sub.add_parser("env", help="print BRIDGE_URL / BRIDGE_TOKEN exports")
    p_env.add_argument("--json", action="store_true")
    p_env.set_defaults(func=env_cmd)

    p_cfg = sub.add_parser("config", help="print MCP client config (HTTP + stdio)")
    p_cfg.set_defaults(func=config_cmd)
    return ap


def _common_up(p: argparse.ArgumentParser) -> None:
    p.add_argument("--host", default=DEFAULT_HOST, help="Bind address (loopback by default)")
    p.add_argument("--port", type=int, default=DEFAULT_PORT,
                   help="Port; 0 picks an ephemeral one and reports it")
    p.add_argument("--peers", type=int, default=1, help="How many mock Studio peers to attach")
    p.add_argument("--place", default="SandboxPlace (virtual Studio)",
                   help="Place name the mock peers report")
    p.add_argument("--read-only", action="store_true", help="Start the bridge in Read-Only Inspector mode")
    p.add_argument("--require-confirm", default="off", choices=["off", "destructive", "write", "all"],
                   help="Pass through to server.py's human-in-the-loop gate")
    p.add_argument("--token-file", help="Override the token path (default <state-dir>/sandbox.token)")
    p.add_argument("--rotate", action="store_true", help="Mint a fresh sandbox token")
    p.add_argument("--detach", action="store_true", help="Return after startup instead of supervising")
    p.add_argument("--force", action="store_true", help="Stop a running sandbox first")
    p.add_argument("--allow-exposed", action="store_true",
                   help="Permit a non-loopback --host (still warned about)")
    p.add_argument("--write-mcp", nargs="?", const=".mcp.json", default=None,
                   help="Write an MCP client config (default ./.mcp.json)")
    p.add_argument("--json", action="store_true", help="Print the session record as JSON")
    p.add_argument("--startup-timeout", type=float, default=30.0)
    p.set_defaults(func=up)


def main(argv: list) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    if not getattr(args, "func", None):
        # Bare invocation means `up`: the whole point is one command.
        args = ap.parse_args([*argv, "up"])
    if getattr(args, "force", False):
        try:
            _stop_all(_read_session(Path(args.state_dir).expanduser().resolve()),
                      Path(args.state_dir).expanduser().resolve(), quiet=True)
        except SystemExit:
            pass
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
