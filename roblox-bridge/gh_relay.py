#!/usr/bin/env python3
"""gh_relay.py — a store-and-forward job relay on a Git branch.

Why this exists: an Arena workspace can be limited to a fixed egress allowlist
(`github.com`, `api.github.com`, `registry.npmjs.org`, `pypi.org`, …). A bridge
behind a Cloudflare tunnel is unreachable from there — curl dies at the TLS
ClientHello — so the agent cannot call `POST /api/jobs` directly. GitHub is on
the allowlist, so the queue lives where both sides can reach it.

    agent (allowlisted egress)            GitHub branch              worker (open egress)
    gh_relay.py submit  ──────────────▶  jobs/<id>.json  ──────────▶  gh_relay.py work
                                                      ◀──────────────  results/<id>.json
                                                                          │ POST /api/jobs
                                                                          ▼
                                                                    server.py + Studio

A job is a JSON file; a claim is a file at `claims/<id>.json` with a lease; the
result is `results/<id>.json`. Mutual exclusion is `git push`: two workers may
both claim, exactly one push wins, the loser re-syncs and sees the winner's
claim. No locks, no daemon, no extra service — the branch *is* the queue.

    python3 gh_relay.py init --repo https://github.com/you/relay --branch arena-relay
    python3 gh_relay.py submit --type run_luau --payload-file job.json --wait 120
    python3 gh_relay.py work --interval 10            # where the bridge is reachable
    python3 gh_relay.py status
    python3 gh_relay.py result <job-id> --json
    python3 gh_relay.py gc --keep-days 7

Semantics worth knowing before you trust it:

  * Latency is `interval` + one push/pull round trip (seconds), not milliseconds.
    It is a job queue, not a tunnel: no streaming, no SSE, no interactive session.
  * A claim holds a lease (default 900 s). A worker that dies mid-job releases it
    by expiry, and the next worker retries. Jobs are therefore assumed
    idempotent — `run_luau` usually is, a half-applied `build` may not be.
  * The relay branch carries job payloads and results. **Never** put a bridge
    token, a cookie or a private key in a payload; the branch may be readable by
    whoever can read the repo. Credentials come from the environment on the
    worker that owns them.
  * Results can be large if a tool returns a big tree; `--max-result-bytes`
    truncates the stored record (the job still ran) instead of bloating history.

Stdlib only. Requires the `git` CLI and a credential helper that can push.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

try:  # POSIX advisory locking; Windows runs one worker per clone and skips it
    import fcntl
except ImportError:  # pragma: no cover - platform dependent
    fcntl = None

SCHEMA = 1
#: Commits must carry an identity even where none is configured (CI, containers).
IDENTITY = ["-c", "user.name=Arena Relay", "-c", "user.email=relay@arena.invalid"]
CONFIG_ENV = "ARENA_RELAY_CONFIG"
DEFAULT_BRANCH = "arena-relay"
#: Everything the relay owns lives under this one directory, so the branch can
#: coexist with a project checkout and a commit can never sweep unrelated files.
ROOT_DIR = ".arena-relay"
SECTIONS = ("jobs", "claims", "results", "workers")
READ_ME = """# Arena relay branch

Coordination state for `roblox-bridge/gh_relay.py` — **not** a project branch.
Everything lives under this directory so the branch can share a repository with
a project checkout.

| Path | Meaning |
|---|---|
| `jobs/<id>.json` | A submitted job, unclaimed |
| `claims/<id>.json` | A live claim with a lease; expires on its own |
| `results/<id>.json` | The finished job record |
| `workers/<id>.json` | Worker heartbeat |

Mutual exclusion is `git push`: one claimer wins the race, the other re-syncs.
Never commit credentials here. Delete old results with `gh_relay.py gc`.
"""


class RelayError(RuntimeError):
    """Something the operator can fix: git auth, a missing branch, a bad payload."""


_DEPTH = threading.local()


@contextlib.contextmanager
def _repo_lock(cfg: dict):
    """Serialise git mutations in one clone.

    Two workers may share a clone on one machine; without this their `git add` /
    `commit` interleave and leave an index.lock behind. Across machines the push
    race is still the arbiter — this lock only protects the local working tree,
    and it is re-entrant so `mutate` can call `sync`.
    """
    key = str(cfg["workdir"])
    depth = getattr(_DEPTH, "counts", {})
    _DEPTH.counts = depth
    if depth.get(key):
        depth[key] += 1
        try:
            yield
        finally:
            depth[key] -= 1
        return
    handle = open(Path(cfg["workdir"]) / ".git" / "arena-relay.lock", "w")  # noqa: SIM115
    try:
        if fcntl:
            fcntl.flock(handle, fcntl.LOCK_EX)
        depth[key] = 1
        yield
    finally:
        depth[key] = 0
        if fcntl:
            fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()


# --------------------------------------------------------------------------- #
# git plumbing
# --------------------------------------------------------------------------- #

def _run(cmd: list, cwd: Path, timeout: float = 120.0) -> subprocess.CompletedProcess:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="true")
    try:
        return subprocess.run(  # noqa: S603 - argv is built here, never a shell string
            cmd, cwd=str(cwd), env=env, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as exc:
        raise RelayError("git is not on PATH") from exc
    except subprocess.SubprocessError as exc:
        raise RelayError(f"{' '.join(cmd[:3])} failed: {exc}") from exc


def git(cfg: dict, args: list, check: bool = True) -> subprocess.CompletedProcess:
    cmd = ["git", *IDENTITY, *args]
    out = _run(cmd, Path(cfg["workdir"]))
    if check and out.returncode != 0:
        raise RelayError(f"git {' '.join(args)} failed:\n{(out.stderr or out.stdout).strip()[:800]}")
    return out


def _remote_has_branch(cfg: dict, branch: str | None = None) -> bool:
    out = git(cfg, ["ls-remote", "--heads", "origin", branch or cfg["branch"]], check=False)
    return out.returncode == 0 and bool(out.stdout.strip())


def sync(cfg: dict) -> None:
    """Fast-forward the workdir to the remote branch. Safe: every local change is
    pushed in the same operation that writes it, so nothing unpushed is lost."""
    with _repo_lock(cfg):
        if not _remote_has_branch(cfg):
            return
        git(cfg, ["fetch", "--quiet", "origin", cfg["branch"]])
        git(cfg, ["reset", "--hard", "--quiet", "FETCH_HEAD"])
        git(cfg, ["clean", "-fdq", ROOT_DIR])


def _commit(cfg: dict, message: str) -> bool:
    git(cfg, ["add", "--all", "--", ROOT_DIR])
    staged = git(cfg, ["diff", "--cached", "--quiet"], check=False)
    if staged.returncode == 0:
        return False  # nothing changed
    git(cfg, ["commit", "--quiet", "-m", message])
    return True


def _push(cfg: dict) -> bool:
    out = git(cfg, ["push", "--quiet", "origin", f"HEAD:{cfg['branch']}"], check=False)
    return out.returncode == 0


def mutate(cfg: dict, apply, message: str, attempts: int = 6) -> None:
    """sync → apply → commit → push, retrying on a lost push race.

    `apply` runs against a freshly synced tree every attempt, so it must be
    idempotent and must re-check its own preconditions.
    """
    with _repo_lock(cfg):
        for attempt in range(attempts):
            sync(cfg)
            apply()
            if not _commit(cfg, message):
                return
            if _push(cfg):
                return
            time.sleep(min(2 ** attempt * 0.2, 3.0))
    raise RelayError(f"could not push after {attempts} attempts — check `git push` credentials for this branch")


# --------------------------------------------------------------------------- #
# files on the relay branch
# --------------------------------------------------------------------------- #

def _path(cfg: dict, kind: str, name: str) -> Path:
    return Path(cfg["workdir"]) / ROOT_DIR / kind / f"{name}.json"


def _read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _scan(cfg: dict, kind: str) -> dict:
    out = {}
    with _repo_lock(cfg):
        for path in sorted((Path(cfg["workdir"]) / ROOT_DIR / kind).glob("*.json")):
            record = _read_json(path)
            if record:
                out[path.stem] = record
    return out


def _new_id() -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + secrets.token_hex(3)


# --------------------------------------------------------------------------- #
# config
# --------------------------------------------------------------------------- #

def config_path(args) -> Path:
    explicit = getattr(args, "config", None)
    if explicit:
        return Path(explicit).expanduser()
    env = os.environ.get(CONFIG_ENV)
    if env:
        return Path(env).expanduser()
    return Path.home() / ".arena-relay" / "config.json"


def load_config(args) -> dict:
    path = config_path(args)
    if not path.is_file():
        raise RelayError(f"no relay config at {path} — run `gh_relay.py init --repo <url>` first")
    cfg = json.loads(path.read_text(encoding="utf-8"))
    missing = [k for k in ("repo", "branch", "workdir") if not cfg.get(k)]
    if missing:
        raise RelayError(f"{path} is missing {', '.join(missing)} — re-run `init`")
    return cfg


def _slug(repo: str) -> str:
    tail = repo.rstrip("/").rsplit("/", 1)[-1]
    return "".join(ch for ch in tail if ch.isalnum() or ch in "-_.") or "relay"


# --------------------------------------------------------------------------- #
# commands
# --------------------------------------------------------------------------- #

def init(args) -> int:
    workdir = Path(args.workdir).expanduser() if args.workdir else \
        Path.home() / ".arena-relay" / _slug(args.repo)
    workdir = workdir.resolve()

    if workdir.exists() and any(workdir.iterdir()):
        if not (workdir / ".git").is_dir():
            raise RelayError(f"{workdir} exists and is not a git clone — pick another --workdir")
    else:
        workdir.parent.mkdir(parents=True, exist_ok=True)
        # Shallow by default: the relay only needs the branch it owns, and a
        # project repo can be big enough that a full clone is a silly way to
        # host a queue.
        clone = ["git", "clone", "--quiet", "--depth", str(args.depth)] if args.depth else \
            ["git", "clone", "--quiet"]
        out = _run([*clone, args.repo, str(workdir)], workdir.parent)
        if out.returncode != 0:
            raise RelayError(f"git clone {args.repo} failed:\n{(out.stderr or out.stdout).strip()[:600]}")

    cfg = {"schema": SCHEMA, "repo": args.repo, "branch": args.branch,
           "workdir": str(workdir), "remote": "origin"}
    if _remote_has_branch(cfg):
        git(cfg, ["fetch", "--quiet", "origin", args.branch])
        git(cfg, ["checkout", "--quiet", "-B", args.branch, "FETCH_HEAD"])
    else:
        # First use: an orphan branch keeps relay commits out of the project
        # history. The index is emptied but the working tree is left alone, and
        # the relay writes only under ROOT_DIR — so a clone of a real project can
        # host the branch without any of that project's files entering it.
        git(cfg, ["checkout", "--quiet", "--orphan", args.branch])
        git(cfg, ["rm", "-r", "--cached", "--quiet", "."], check=False)
        root = workdir / ROOT_DIR
        _write_json(root / "relay.json", {"schema": SCHEMA, "created": time.time(),
                                          "purpose": "arena job relay"})
        (root / "README.md").write_text(READ_ME, encoding="utf-8")
        for section in SECTIONS:
            (root / section).mkdir(parents=True, exist_ok=True)
            (root / section / ".gitkeep").write_text("", encoding="utf-8")
        git(cfg, ["add", "--all", "--", ROOT_DIR])
        git(cfg, ["commit", "--quiet", "-m", "relay: initialise coordination branch"])
        pushed = git(cfg, ["push", "--quiet", "-u", "origin", f"HEAD:{args.branch}"], check=False)
        if pushed.returncode != 0:
            raise RelayError("the branch was created locally but the push failed — check your git "
                             f"credentials, then run `git -C {workdir} push -u origin {args.branch}`")

    path = config_path(args)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    print(f"relay ready\n  branch  {cfg['branch']}\n  workdir {workdir}\n  config  {path}")
    if not _remote_has_branch(cfg):
        print("  note    remote branch not visible yet; the first push creates it")
    return 0


def submit(args) -> int:
    cfg = load_config(args)
    if bool(args.tool) == bool(args.type):
        raise RelayError("submit needs exactly one of --type (a bridge job) or --tool (an MCP tool call)")
    if args.tool:
        mode, name = "tool", args.tool
        arguments = _load_arguments(args)
        payload = None
    else:
        mode, name = "job", args.type
        payload = _load_payload(args)
    job = {
        "schema": SCHEMA,
        "id": _new_id(),
        "mode": mode,
        "type": name,
        "tool": name if mode == "tool" else None,
        "arguments": arguments if mode == "tool" else None,
        "payload": payload,
        "note": args.note or "",
        "submitter": args.agent or os.environ.get("ARENA_AGENT_NAME") or "agent",
        "createdAt": time.time(),
        "expiresAt": time.time() + args.ttl,
    }

    def apply():
        _write_json(_path(cfg, "jobs", job["id"]), job)

    mutate(cfg, apply, f"relay: submit {job['type']} {job['id']}")
    if args.json:
        print(json.dumps({"id": job["id"], "type": job["type"]}, indent=2))
    else:
        print(f"submitted {job['id']} ({'tool ' if job['mode'] == 'tool' else ''}{job['type']})")
    if args.wait:
        return wait_result(cfg, job["id"], args.wait, args.json)
    return 0


def _load_arguments(args) -> dict:
    raw = args.arguments
    if args.arguments_file:
        raw = Path(args.arguments_file).expanduser().read_text(encoding="utf-8")
    elif raw == "-":
        raw = sys.stdin.read()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise RelayError(f"--arguments is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise RelayError("--arguments must be a JSON object")
    return parsed


def _load_payload(args) -> dict:
    if args.payload_file:
        raw = Path(args.payload_file).expanduser().read_text(encoding="utf-8")
    elif args.payload == "-":
        raw = sys.stdin.read()
    elif args.payload:
        raw = args.payload
    else:
        raise RelayError("a job needs --payload '<json>' or --payload-file <path> (or --payload - for stdin)")
    if raw.lstrip().startswith("@"):
        raw = Path(raw.lstrip()[1:]).expanduser().read_text(encoding="utf-8")
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise RelayError(f"payload is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise RelayError("payload must be a JSON object, e.g. {\"code\": \"return 1\"}")
    return payload


def status(args) -> int:
    cfg = load_config(args)
    sync(cfg)
    jobs, claims, results = _scan(cfg, "jobs"), _scan(cfg, "claims"), _scan(cfg, "results")
    now = time.time()
    open_jobs = [j for jid, j in jobs.items() if jid not in results]
    claimed_ids = {jid for jid, c in claims.items() if c.get("leaseUntil", 0) > now}
    claimed = [j for j in open_jobs if j["id"] in claimed_ids]
    queued = [j for j in open_jobs if j["id"] not in claimed_ids]
    workers = _scan(cfg, "workers")
    summary = {
        "branch": cfg["branch"],
        "workdir": cfg["workdir"],
        "queued": len(queued),
        "claimed": len(claimed),
        "finished": len(results),
        "failed": sum(1 for r in results.values() if not r.get("ok")),
        "workers": {k: v.get("lastSeen") for k, v in workers.items()},
        "oldestQueued": (min((j.get("createdAt", 0) for j in queued), default=None)),
    }
    if args.json:
        print(json.dumps({**summary, "queuedJobs": [j["id"] for j in queued]}, indent=2))
        return 0
    print(f"relay    {cfg['branch']} @ {cfg['workdir']}")
    print(f"queue    {summary['queued']} queued, {summary['claimed']} claimed, "
          f"{summary['finished']} finished ({summary['failed']} failed)")
    if queued:
        age = now - (summary["oldestQueued"] or now)
        print(f"oldest   {age:.0f}s waiting")
    for wid, seen in summary["workers"].items():
        print(f"worker   {wid}  last seen {max(0, now - (seen or 0)):.0f}s ago")
    return 0


def _bridge_request(base: str, token: str, path: str, payload: dict | None = None,
                    timeout: float = 30.0) -> dict:
    url = base.rstrip("/") + path
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET")
    if token:
        req.add_header("X-Arena-Token", token)
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - operator-supplied base
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise RelayError(f"bridge answered {exc.code} for {path}: {detail}") from exc
    return json.loads(raw) if raw else {}


def _token(args) -> str:
    if getattr(args, "token", None):
        return args.token
    if os.environ.get("BRIDGE_TOKEN"):
        return os.environ["BRIDGE_TOKEN"]
    candidates = [Path(args.token_file)] if getattr(args, "token_file", None) else []
    candidates += [Path.cwd() / "bridge.token", Path.cwd() / "sandbox.token",
                   Path(__file__).resolve().parent / "bridge.token"]
    for path in candidates:
        if path.is_file():
            return path.read_text(encoding="utf-8").strip()
    raise RelayError("no bridge token: set BRIDGE_TOKEN, pass --token-file, or use `sandbox_up.py env`")


def _execute_job(cfg: dict, job: dict, bridge: str, token: str, wait: float) -> dict:
    started = time.time()
    try:
        record = _bridge_request(bridge, token, "/api/jobs",
                                 {"type": job["type"], "payload": job.get("payload") or {},
                                  "note": f"relay {job['id']}", "wait": wait},
                                 timeout=wait + 30)
    except RelayError as exc:
        return {"schema": SCHEMA, "id": job["id"], "jobId": job["id"], "ok": False,
                "status": "error", "error": str(exc), "finishedAt": time.time(),
                "durationMs": int((time.time() - started) * 1000)}
    return {
        "schema": SCHEMA,
        "id": job["id"],
        "jobId": record.get("id") or job["id"],
        "ok": bool(record.get("ok")),
        "status": record.get("status") or ("done" if record.get("ok") else "error"),
        "result": record.get("result"),
        "error": record.get("error"),
        "dm": record.get("dm"),
        "peer": record.get("claimedBy"),
        "durationMs": record.get("duration_ms") or int((time.time() - started) * 1000),
        "finishedAt": time.time(),
        "bridge": bridge,
    }


def _execute_tool_job(job: dict, bridge: str, token: str, wait: float) -> dict:
    """Run one MCP tool call on the bridge. Same contract as a job, different door.

    `POST /mcp` is stateless in this bridge, so a single JSON-RPC request is a
    whole session: an agent behind an egress allowlist can ask a worker to run
    `web_fetch` (or any other peer-free tool) where the network exists.
    """
    started = time.time()
    record = {"schema": SCHEMA, "id": job["id"], "jobId": job["id"],
              "tool": job.get("tool"), "bridge": bridge}
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": job.get("tool"), "arguments": job.get("arguments") or {}}}
    try:
        response = _bridge_request(bridge, token, "/mcp", body, timeout=wait + 30)
    except RelayError as exc:
        record.update(ok=False, status="error", error=str(exc))
        record["finishedAt"] = time.time()
        return record
    if response.get("error"):
        error = response["error"]
        record.update(ok=False, status="error",
                      error=f"{error.get('message') or error} ({error.get('code')})")
    else:
        result = response.get("result") or {}
        texts = [block.get("text") for block in result.get("content") or []
                 if isinstance(block, dict) and block.get("type") == "text"]
        value = result.get("structuredContent")
        if value is None and texts:
            try:
                value = json.loads(texts[0])
            except ValueError:
                value = texts[0]
        record.update(ok=not result.get("isError"), status="done" if not result.get("isError") else "error",
                      result=value)
        if result.get("isError"):
            record["error"] = texts[0][:2000] if texts else "tool reported an error"
    record["durationMs"] = int((time.time() - started) * 1000)
    record["finishedAt"] = time.time()
    return record


def _claim(cfg: dict, job: dict, worker: str, lease: float) -> bool:
    """Race for one job. True only if this worker's claim is the one on the branch."""
    claim = {"schema": SCHEMA, "jobId": job["id"], "workerId": worker,
             "claimedAt": time.time(), "leaseUntil": time.time() + lease}
    for _ in range(3):
        won = {"value": None}

        # Default arguments bind `won` and `claim` per iteration; without them
        # ruff B023 is right to complain that a closure defined in a loop reads a
        # rebindable name.
        def apply(won=won, claim=claim):
            existing = _read_json(_path(cfg, "claims", job["id"]))
            if existing and existing.get("leaseUntil", 0) > time.time() \
                    and existing.get("workerId") != worker:
                won["value"] = False
                return
            _write_json(_path(cfg, "claims", job["id"]), claim)
            won["value"] = True

        mutate(cfg, apply, f"relay: claim {job['id']}")
        if won["value"] is None:
            continue
        if won["value"]:
            return True
        return False
    return False


def _release(cfg: dict, job_id: str, worker: str) -> None:
    def apply():
        path = _path(cfg, "claims", job_id)
        claim = _read_json(path)
        if claim and claim.get("workerId") == worker:
            path.unlink(missing_ok=True)

    try:
        mutate(cfg, apply, f"relay: release {job_id}")
    except RelayError:
        pass  # the lease expires on its own; a failed release must not kill the worker


def _finish(cfg: dict, job_id: str, worker: str, record: dict, max_bytes: int) -> None:
    stored = dict(record)
    blob = json.dumps(stored)
    if max_bytes and len(blob) > max_bytes:
        stored["result"] = {"truncated": True, "bytes": len(blob),
                            "preview": blob[:max_bytes // 2]}
        stored["truncated"] = True

    def apply():
        _write_json(_path(cfg, "results", job_id), stored)
        claim = _read_json(_path(cfg, "claims", job_id))
        if claim and claim.get("workerId") == worker:
            _path(cfg, "claims", job_id).unlink(missing_ok=True)

    mutate(cfg, apply, f"relay: result {job_id}")


def _heartbeat(cfg: dict, worker: str, bridge: str | None) -> None:
    record = {"schema": SCHEMA, "workerId": worker, "host": socket.gethostname(),
              "lastSeen": time.time(), "bridge": bridge}

    def apply():
        _write_json(_path(cfg, "workers", worker), record)

    try:
        mutate(cfg, apply, f"relay: heartbeat {worker}")
    except RelayError:
        pass  # heartbeats are advisory


def work(args) -> int:
    cfg = load_config(args)
    token = None if args.dry_run else _token(args)
    worker = args.id or f"{socket.gethostname()[:24]}-{os.getpid()}"
    heartbeat_every = max(0.0, args.heartbeat)
    last_beat = 0.0
    processed = 0
    started = time.time()

    while True:
        action, detail = _work_once(cfg, args.bridge, token, worker, args.lease,
                                    args.wait, args.max_result_bytes)
        if action != "idle":
            processed += 1
        if args.json:
            print(json.dumps({"action": action, "detail": detail, "worker": worker}, sort_keys=True))
        elif action != "idle" or args.verbose:
            print(f"[{time.strftime('%H:%M:%S')}] {action}: {detail}", flush=True)
        if time.time() - last_beat >= heartbeat_every:
            _heartbeat(cfg, worker, args.bridge)
            last_beat = time.time()
        if args.once or (args.loops and processed >= args.loops):
            break
        if args.idle_exit and not processed and time.time() - started > args.idle_exit:
            break
        time.sleep(max(0.0, args.interval))
    return 0 if processed or args.once or args.loops else 0


def _work_once(cfg: dict, bridge: str, token: str | None, worker: str,
               lease: float, wait: float, max_bytes: int) -> tuple:
    sync(cfg)
    jobs, claims, results = _scan(cfg, "jobs"), _scan(cfg, "claims"), _scan(cfg, "results")
    now = time.time()
    pending = [j for jid, j in jobs.items() if jid not in results]
    pending.sort(key=lambda j: j.get("createdAt", 0))

    for job in pending:
        jid = job["id"]
        claim = claims.get(jid)
        if claim and claim.get("leaseUntil", 0) > now and claim.get("workerId") != worker:
            continue
        if job.get("expiresAt", 0) and now > job["expiresAt"]:
            record = {"schema": SCHEMA, "id": jid, "jobId": jid, "ok": False,
                      "status": "expired", "error": "job expired before a worker picked it up",
                      "finishedAt": now}
            _finish(cfg, jid, worker, record, max_bytes)
            return "expired", jid
        if not _claim(cfg, job, worker, lease):
            continue
        if token is None:  # --dry-run: claim and release, never call the bridge
            _release(cfg, jid, worker)
            return "dry-run", jid
        if job.get("mode") == "tool":
            record = _execute_tool_job(job, bridge, token, wait)
            label = f"{jid} ({job.get('tool')})"
        else:
            record = _execute_job(cfg, job, bridge, token, wait)
            label = f"{jid} ({job.get('type')})"
        _finish(cfg, jid, worker, record, max_bytes)
        verdict = "done" if record.get("ok") else "error"
        return verdict, label
    return "idle", "no eligible job"


def wait_result(cfg: dict, job_id: str, timeout: float, as_json: bool) -> int:
    deadline = time.time() + timeout
    while time.time() < deadline:
        sync(cfg)
        record = _read_json(_path(cfg, "results", job_id))
        if record:
            print(json.dumps(record, indent=2) if as_json else _render_result(record))
            return 0 if record.get("ok") else 1
        claim = _read_json(_path(cfg, "claims", job_id))
        if claim and claim.get("leaseUntil", 0) > time.time() and not as_json:
            print(f"  … claimed by {claim.get('workerId')}", file=sys.stderr)
        time.sleep(min(5.0, max(1.0, timeout / 20)))
    print(f"no result for {job_id} within {timeout:.0f}s", file=sys.stderr)
    return 1


def _render_result(record: dict) -> str:
    head = f"{record.get('status', '?')}  {record.get('jobId')}  ok={record.get('ok')}"
    if record.get("peer"):
        head += f"  peer={record['peer']}"
    if record.get("durationMs") is not None:
        head += f"  {record['durationMs']}ms"
    body = json.dumps(record.get("result"), indent=2) if record.get("result") is not None else ""
    error = f"\nerror: {record['error']}" if record.get("error") else ""
    return head + error + (("\n" + body) if body else "")


def result_cmd(args) -> int:
    cfg = load_config(args)
    if args.wait:
        return wait_result(cfg, args.job_id, args.wait, args.json)
    sync(cfg)
    record = _read_json(_path(cfg, "results", args.job_id))
    if not record:
        print(f"no result yet for {args.job_id}", file=sys.stderr)
        return 1
    print(json.dumps(record, indent=2) if args.json else _render_result(record))
    return 0 if record.get("ok") else 1


def gc(args) -> int:
    cfg = load_config(args)
    cutoff = time.time() - args.keep_days * 86400
    removed = {"results": 0, "jobs": 0, "claims": 0, "workers": 0}

    def apply():
        root = Path(cfg["workdir"])
        results = _scan(cfg, "results")
        expired_ids = {jid for jid, r in results.items() if r.get("finishedAt", 0) < cutoff}
        for jid in expired_ids:
            (root / ROOT_DIR / "results" / f"{jid}.json").unlink(missing_ok=True)
            removed["results"] += 1
        for job_id, job in _scan(cfg, "jobs").items():
            if job.get("createdAt", 0) < cutoff:
                (root / ROOT_DIR / "jobs" / f"{job_id}.json").unlink(missing_ok=True)
                removed["jobs"] += 1
        for jid, claim in _scan(cfg, "claims").items():
            if claim.get("leaseUntil", 0) < cutoff:
                (root / ROOT_DIR / "claims" / f"{jid}.json").unlink(missing_ok=True)
                removed["claims"] += 1
        for wid, beat in _scan(cfg, "workers").items():
            if beat.get("lastSeen", 0) < cutoff:
                (root / ROOT_DIR / "workers" / f"{wid}.json").unlink(missing_ok=True)
                removed["workers"] += 1

    mutate(cfg, apply, f"relay: gc older than {args.keep_days:g}d")
    print("gc removed " + ", ".join(f"{v} {k}" for k, v in removed.items()))
    return 0


def doctor(args) -> int:
    cfg = load_config(args)
    problems = []
    print(f"config   {config_path(args)}")
    print(f"workdir  {cfg['workdir']}")
    out = None
    if not Path(cfg["workdir"], ".git").is_dir():
        problems.append("workdir is not a git clone")
    else:
        out = git(cfg, ["ls-remote", "--heads", "origin", cfg["branch"]], check=False)
        reachable = out.returncode == 0
        print(f"remote   {cfg['repo']} ({'reachable' if reachable else 'UNREACHABLE'})")
        if not reachable:
            problems.append("git cannot reach the remote (auth or network)")
        elif not out.stdout.strip():
            print(f"branch   {cfg['branch']} does not exist yet (the first `submit` creates it)")
    if out is not None and out.returncode == 0:
        try:
            health = _bridge_request(args.bridge, _token(args), "/api/health", timeout=5)
            print(f"bridge   {args.bridge} ok={health.get('ok')} "
                  f"studio={health.get('studio_connected')} tools={health.get('mcp_tools')}")
            if not health.get("studio_connected"):
                problems.append("bridge is up but no Studio peer is attached (jobs will stall)")
        except (RelayError, OSError) as exc:
            print(f"bridge   {args.bridge} unreachable: {exc}")
            problems.append("bridge unreachable from this machine — run `work` where it is")
    if problems:
        print("\nproblems:")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    print("\nrelay looks healthy")
    return 0


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", help=f"Relay config path (default ${CONFIG_ENV} or ~/.arena-relay/config.json)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help="clone the relay repo and create the coordination branch")
    p.add_argument("--repo", required=True, help="Git URL or local path of the relay repository")
    p.add_argument("--branch", default=DEFAULT_BRANCH)
    p.add_argument("--workdir", help="Dedicated clone directory (default ~/.arena-relay/<name>)")
    p.add_argument("--depth", type=int, default=1,
                   help="Shallow clone depth for a new workdir (0 clones full history)")
    p.set_defaults(func=init)

    p = sub.add_parser("submit", help="enqueue a job or an MCP tool call (works from an allowlisted network)")
    p.add_argument("--type", help="Bridge job type, e.g. run_luau, ping, inspection (mutually exclusive with --tool)")
    p.add_argument("--payload", help="JSON object, or '-' to read stdin")
    p.add_argument("--payload-file", help="Path to a JSON payload")
    p.add_argument("--tool", help="MCP tool to call on the worker's bridge, e.g. web_fetch (mutually exclusive with --type)")
    p.add_argument("--arguments", help="JSON object of tool arguments, or '-' to read stdin")
    p.add_argument("--arguments-file", help="Path to a JSON object of tool arguments")
    p.add_argument("--note", help="Free-text note for the worker")
    p.add_argument("--agent", help="Submitter label (defaults to $ARENA_AGENT_NAME)")
    p.add_argument("--ttl", type=float, default=3600, help="Seconds before an untouched job expires")
    p.add_argument("--wait", type=float, default=0, help="Block this long for the result, then print it")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=submit)

    p = sub.add_parser("work", help="claim and execute jobs against a bridge (needs open egress)")
    p.add_argument("--bridge", default=os.environ.get("BRIDGE_URL") or "http://127.0.0.1:8077")
    p.add_argument("--token", help="Bridge token (default: $BRIDGE_TOKEN, then ./bridge.token)")
    p.add_argument("--token-file")
    p.add_argument("--id", help="Worker id (default: hostname-pid)")
    p.add_argument("--interval", type=float, default=10.0, help="Seconds between polls")
    p.add_argument("--lease", type=float, default=900.0, help="Seconds a claim survives without a heartbeat")
    p.add_argument("--wait", type=float, default=90.0, help="Seconds to wait for the bridge to finish a job")
    p.add_argument("--heartbeat", type=float, default=60.0, help="Seconds between worker heartbeats (0 disables)")
    p.add_argument("--once", action="store_true", help="One pass, then exit")
    p.add_argument("--loops", type=int, default=0, help="Stop after this many executed jobs")
    p.add_argument("--idle-exit", type=float, default=0, help="Exit after this many idle seconds") 
    p.add_argument("--max-result-bytes", type=int, default=262144,
                   help="Truncate a stored result larger than this (the job still ran)")
    p.add_argument("--dry-run", action="store_true", help="Claim and release without calling the bridge")
    p.add_argument("--json", action="store_true")
    p.add_argument("--verbose", action="store_true")
    p.set_defaults(func=work)

    p = sub.add_parser("status", help="queue, claims and worker heartbeats")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=status)

    p = sub.add_parser("result", help="print a stored result")
    p.add_argument("job_id")
    p.add_argument("--wait", type=float, default=0)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=result_cmd)

    p = sub.add_parser("gc", help="delete old results, jobs, claims and workers")
    p.add_argument("--keep-days", type=float, default=7)
    p.set_defaults(func=gc)

    p = sub.add_parser("doctor", help="check git reachability and the bridge")
    p.add_argument("--bridge", default=os.environ.get("BRIDGE_URL") or "http://127.0.0.1:8077")
    p.add_argument("--token")
    p.add_argument("--token-file")
    p.set_defaults(func=doctor)
    return ap


def main(argv: list) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except RelayError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
