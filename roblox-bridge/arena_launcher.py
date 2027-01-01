#!/usr/bin/env python3
"""Double-click launcher and safe updater for the Arena Roblox Bridge.

The launcher is intentionally stdlib-only. It reuses setup.py for bridge actions,
supports Git checkouts and GitHub ZIP installations, and never packages or edits
bridge.token, MCP configuration, or bridge_state while updating.
"""

from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import json
import os
import platform
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
LAUNCHER_VERSION = "8.5.0"
DEFAULT_REPOSITORY = "Clovetie/Tunneling"
UPDATE_TASK_NAME = "ArenaRobloxBridgeAutoUpdate"
METADATA_FILE = ".arena-update.json"
MANAGED_FILES_FILE = ".arena-managed-files"
PRESERVED_RELATIVE_PATHS = frozenset({
    "bridge.token", ".mcp.json", ".vscode/mcp.json", ".env", METADATA_FILE,
    MANAGED_FILES_FILE, "bridge_state", "snapshots", "dist", "release-artifacts",
})
FORBIDDEN_ARCHIVE_PARTS = frozenset({
    "bridge.token", "tokens.json", ".mcp.json", ".env", "bus.json",
})


class UpdateError(RuntimeError):
    """A safe, operator-actionable update failure."""


def run_command(cmd, cwd=None, timeout=120, check=True):
    return subprocess.run(
        [str(part) for part in cmd], cwd=str(cwd) if cwd else None,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, check=False,
    ) if not check else _checked_command(cmd, cwd, timeout)


def _checked_command(cmd, cwd, timeout):
    result = subprocess.run(
        [str(part) for part in cmd], cwd=str(cwd) if cwd else None,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, check=False,
    )
    if result.returncode:
        detail = (result.stderr or result.stdout or "no output").strip()
        raise UpdateError(f"command failed ({result.returncode}): {' '.join(map(str, cmd))}\n{detail}")
    return result


def _version_tuple(value):
    try:
        return tuple(int(part) for part in str(value).strip().lstrip("vV").split("."))
    except (TypeError, ValueError):
        return (0, 0, 0)


_VERSION_LITERAL_RE = re.compile(r'^VERSION = "([0-9.]+)"', re.M)


def _tree_version(bridge_dir):
    """Version literal of a bridge tree: `_version.py` (current single source)
    first, then the legacy `server.py` literal so older staged trees parse."""
    for name in ("_version.py", "server.py"):
        try:
            match = _VERSION_LITERAL_RE.search((bridge_dir / name).read_text(encoding="utf-8"))
        except OSError:
            continue
        if match:
            return match.group(1)
    return "unknown"


def _installed_version(root):
    return _tree_version(root / "roblox-bridge")


def _metadata(root):
    try:
        raw = json.loads((root / METADATA_FILE).read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _is_preserved(relative):
    path = PurePosixPath(relative)
    return any(path == PurePosixPath(item) or item in path.parts for item in PRESERVED_RELATIVE_PATHS)


def _github_json(url, timeout=20):
    request = urllib.request.Request(url, headers={
        "User-Agent": f"ArenaBridge-Launcher/{LAUNCHER_VERSION}",
        "Accept": "application/vnd.github+json",
    })
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _download(url, destination, timeout=60):
    request = urllib.request.Request(url, headers={"User-Agent": f"ArenaBridge-Launcher/{LAUNCHER_VERSION}"})
    with urllib.request.urlopen(request, timeout=timeout) as response, destination.open("wb") as output:
        shutil.copyfileobj(response, output)


def _remote_matches(remote, repository):
    value = (remote or "").strip().rstrip("/")
    if value.endswith(".git"):
        value = value[:-4]
    return value.lower().endswith("/" + repository.lower()) or value.lower() == repository.lower()


def _safe_relative(name):
    if "\\" in name or re.match(r"^[A-Za-z]:", name):
        raise UpdateError(f"unsafe archive path: {name}")
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise UpdateError(f"unsafe archive path: {name}")
    if any(part.lower() in FORBIDDEN_ARCHIVE_PARTS for part in path.parts):
        raise UpdateError(f"archive contains a credential or runtime-state file: {name}")
    return path.as_posix()


class ArenaUpdater:
    """Check and apply updates without overwriting local bridge state."""

    def __init__(self, root=ROOT, repository=DEFAULT_REPOSITORY, channel=None,
                 run=run_command, fetch_json=_github_json, download=_download):
        self.root = Path(root).resolve()
        self.repository = repository
        self.channel = (channel or _metadata(self.root).get("channel") or "branch").lower()
        if self.channel not in ("branch", "release"):
            raise UpdateError("update channel must be 'branch' or 'release'")
        self.run = run
        self.fetch_json = fetch_json
        self.download = download
        self.api = f"https://api.github.com/repos/{repository}"

    def check(self, timeout=20):
        current = _installed_version(self.root)
        if (self.root / ".git").exists():
            return self._check_git(current, timeout)
        if self.channel == "release":
            return self._check_release(current, timeout)
        return self._check_branch_zip(current, timeout)

    def _check_git(self, current, timeout):
        branch = self.run(["git", "symbolic-ref", "--short", "HEAD"], self.root).stdout.strip()
        if branch != "main":
            raise UpdateError(f"Git checkout is on '{branch}'; switch to main before automatic updates")
        dirty = self.run(["git", "status", "--porcelain"], self.root).stdout.strip()
        if dirty:
            raise UpdateError("Git checkout has local changes; commit or move them before updating")
        remote = self.run(["git", "remote", "get-url", "origin"], self.root).stdout.strip()
        if not _remote_matches(remote, self.repository):
            raise UpdateError(f"origin does not point to {self.repository}")
        local = self.run(["git", "rev-parse", "HEAD"], self.root).stdout.strip()
        listed = self.run(["git", "ls-remote", "origin", "refs/heads/main"], self.root,
                          timeout=timeout).stdout.split()
        latest = listed[0] if listed else ""
        if not re.fullmatch(r"[0-9a-f]{40,64}", latest):
            raise UpdateError("GitHub did not return a valid main revision")
        return {
            "ok": True, "source": "git", "repository": self.repository,
            "currentVersion": current, "latestVersion": self._remote_file_version(latest, timeout),
            "currentRevision": local, "latestRevision": latest,
            "updateAvailable": local != latest, "channel": "branch",
        }

    def _remote_file_version(self, revision, timeout):
        payload = self.fetch_json(f"{self.api}/contents/roblox-bridge/server.py?ref={revision}", timeout)
        try:
            source = base64.b64decode(payload["content"]).decode("utf-8")
            match = _VERSION_LITERAL_RE.search(source)
            if match:
                return match.group(1)
            if "from _version import" in source:
                # Current trees stamp the version in _version.py only.
                payload = self.fetch_json(
                    f"{self.api}/contents/roblox-bridge/_version.py?ref={revision}", timeout)
                match = _VERSION_LITERAL_RE.search(
                    base64.b64decode(payload["content"]).decode("utf-8"))
                return match.group(1) if match else "unknown"
            return "unknown"
        except (KeyError, ValueError, TypeError) as exc:
            raise UpdateError("could not read the remote bridge version") from exc

    def _check_branch_zip(self, current, timeout):
        commit = self.fetch_json(f"{self.api}/commits/main", timeout)
        revision = commit.get("sha", "")
        if not re.fullmatch(r"[0-9a-f]{40,64}", revision):
            raise UpdateError("GitHub did not return a valid main revision")
        marker = _metadata(self.root)
        return {
            "ok": True, "source": "branch-zip", "repository": self.repository,
            "currentVersion": current, "latestVersion": self._remote_file_version(revision, timeout),
            "currentRevision": marker.get("revision"), "latestRevision": revision,
            "updateAvailable": marker.get("revision") != revision, "channel": "branch",
        }

    def _check_release(self, current, timeout):
        release = self.fetch_json(f"{self.api}/releases/latest", timeout)
        tag = release.get("tag_name") or ""
        if not tag:
            raise UpdateError("the latest GitHub release has no tag")
        assets = release.get("assets") or []
        archive = next((a for a in assets if str(a.get("name", "")).endswith(".zip")), None)
        checksum = next((a for a in assets if str(a.get("name", "")) == str(archive or {}).get("name", "") + ".sha256"), None)
        if not archive or not checksum:
            raise UpdateError("the latest release needs a .zip asset and a matching .zip.sha256 asset")
        marker = _metadata(self.root)
        latest = tag.lstrip("vV")
        return {
            "ok": True, "source": "release-zip", "repository": self.repository,
            "currentVersion": current, "latestVersion": latest,
            "currentRevision": marker.get("revision"), "latestRevision": tag,
            "updateAvailable": marker.get("revision") != tag and _version_tuple(latest) != _version_tuple(current),
            "channel": "release", "archive": archive["browser_download_url"],
            "checksum": checksum["browser_download_url"],
        }

    def apply(self, plan=None, timeout=120, smoke=True):
        plan = plan or self.check(timeout=20)
        if not plan.get("updateAvailable"):
            return {**plan, "changed": False}
        if plan["source"] == "git":
            return self._apply_git(plan, timeout, smoke)
        (self.root / "bridge_state" / "updates").mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix="arena-update-", dir=self.root / "bridge_state" / "updates"))
        try:
            archive = work / "update.zip"
            if plan["source"] == "branch-zip":
                self.download(f"https://codeload.github.com/{self.repository}/zip/{plan['latestRevision']}", archive, timeout)
                tree = self.fetch_json(f"{self.api}/git/trees/{plan['latestRevision']}?recursive=1", timeout)
                managed = extract_verified_branch_archive(archive, work / "stage", tree)
            else:
                sidecar = work / "update.zip.sha256"
                self.download(plan["checksum"], sidecar, timeout)
                self.download(plan["archive"], archive, timeout)
                verify_release_archive(archive, sidecar)
                managed = extract_release_archive(archive, work / "stage")
            version = validate_stage(work / "stage", expected_version=plan.get("latestVersion"), smoke=smoke)
            install_stage(self.root, work / "stage", managed)
            write_update_metadata(self.root, plan, version)
            return {**plan, "changed": True, "installedVersion": version}
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _apply_git(self, plan, timeout, smoke):
        old = self.run(["git", "rev-parse", "HEAD"], self.root).stdout.strip()
        self.run(["git", "fetch", "origin", "main"], self.root, timeout=timeout)
        new = self.run(["git", "rev-parse", "FETCH_HEAD"], self.root).stdout.strip()
        if new != plan["latestRevision"]:
            raise UpdateError("main advanced while updating; run update again")
        (self.root / "bridge_state" / "updates").mkdir(parents=True, exist_ok=True)
        stage = Path(tempfile.mkdtemp(prefix="arena-git-stage-", dir=self.root / "bridge_state" / "updates"))
        try:
            self.run(["git", "worktree", "add", "--detach", str(stage), new], self.root, timeout=timeout)
            version = validate_stage(stage, smoke=smoke)
            self.run(["git", "merge", "--ff-only", new], self.root, timeout=timeout)
            return {**plan, "changed": True, "installedVersion": version, "previousRevision": old}
        finally:
            self.run(["git", "worktree", "remove", "--force", str(stage)], self.root, timeout=30, check=False)
            shutil.rmtree(stage, ignore_errors=True)


def extract_verified_branch_archive(archive_path, stage, tree):
    """Verify every file against the commit tree's Git blob SHA before extraction."""
    if tree.get("truncated"):
        raise UpdateError("GitHub tree response is truncated; refusing an incomplete update")
    expected = {item["path"]: item["sha"] for item in tree.get("tree", []) if item.get("type") == "blob"}
    if not expected:
        raise UpdateError("GitHub tree contains no files")
    stage = Path(stage)
    seen = {}
    with zipfile.ZipFile(archive_path) as archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            parts = PurePosixPath(info.filename).parts
            if len(parts) < 2:
                raise UpdateError(f"unexpected GitHub archive entry: {info.filename}")
            relative = _safe_relative("/".join(parts[1:]))
            if relative not in expected:
                raise UpdateError(f"archive file is not in the commit tree: {relative}")
            data = archive.read(info)
            blob = hashlib.sha1(b"blob " + str(len(data)).encode("ascii") + b"\0" + data).hexdigest()
            if blob != expected[relative]:
                raise UpdateError(f"Git blob hash mismatch: {relative}")
            target = stage / Path(*PurePosixPath(relative).parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            seen[relative] = blob
    if set(seen) != set(expected):
        missing = sorted(set(expected) - set(seen))[:5]
        raise UpdateError(f"archive does not match the complete commit tree; missing {missing}")
    return sorted(seen)


def verify_release_archive(archive, sidecar):
    """Verify a release ZIP and its sidecar, then its internal per-file manifest."""
    actual = hashlib.sha256(Path(archive).read_bytes()).hexdigest()
    recorded = Path(sidecar).read_text(encoding="utf-8").strip().split()[0]
    if actual != recorded:
        raise UpdateError("release ZIP SHA-256 does not match its sidecar")
    with zipfile.ZipFile(archive) as zf:
        names = zf.namelist()
        if not names:
            raise UpdateError("release ZIP is empty")
        prefix = PurePosixPath(names[0]).parts[0] + "/"
        manifest = prefix + "MANIFEST.sha256"
        if manifest not in names:
            raise UpdateError("release ZIP is missing MANIFEST.sha256")
        expected = {}
        for line in zf.read(manifest).decode("utf-8").splitlines():
            if line.strip():
                digest, relative = line.split("  ", 1)
                expected[relative] = digest
        content = set()
        for name in names:
            if name == manifest or name.endswith("/"):
                continue
            if not name.startswith(prefix):
                raise UpdateError(f"unexpected release path: {name}")
            relative = _safe_relative(name[len(prefix):])
            content.add(relative)
            digest = hashlib.sha256(zf.read(name)).hexdigest()
            if expected.get(relative) != digest:
                raise UpdateError(f"release manifest mismatch: {relative}")
        if content != set(expected):
            raise UpdateError("release manifest does not match the archive contents")
    return actual


def extract_release_archive(archive_path, stage):
    stage = Path(stage)
    with zipfile.ZipFile(archive_path) as zf:
        names = [name for name in zf.namelist() if not name.endswith("/")]
        prefix = PurePosixPath(names[0]).parts[0] + "/"
        managed = []
        for name in names:
            relative = _safe_relative(name[len(prefix):])
            target = stage / Path(*PurePosixPath(relative).parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(zf.read(name))
            managed.append(relative)
    return sorted(managed)


def _smoke_test_bridge(stage, timeout=15):
    """Start the staged server on loopback and require its exact health version."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    token = secrets.token_hex(16)
    state = Path(stage) / "bridge_state"
    process = subprocess.Popen(
        [sys.executable, str(Path(stage) / "roblox-bridge" / "server.py"),
         "--port", str(port), "--token", token, "--state-dir", str(state)],
        cwd=str(Path(stage) / "roblox-bridge"), stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
        env={**os.environ, "PYTHONUTF8": "1"},
    )
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            if process.poll() is not None:
                output = process.stdout.read() if process.stdout else ""
                raise UpdateError(f"staged bridge exited during smoke test:\n{output[-2000:]}")
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                if payload.get("ok") is True and payload.get("version"):
                    return payload["version"]
            except (OSError, ValueError, urllib.error.URLError):
                time.sleep(0.15)
        raise UpdateError("staged bridge did not become healthy before the smoke-test timeout")
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        if process.stdout:
            process.stdout.close()


def validate_stage(stage, expected_version=None, smoke=True):
    stage = Path(stage)
    server = stage / "roblox-bridge" / "server.py"
    if not server.is_file():
        raise UpdateError("staged update is missing roblox-bridge/server.py")
    for source in (stage / "roblox-bridge").glob("*.py"):
        try:
            compile(source.read_text(encoding="utf-8"), str(source), "exec")
        except (OSError, SyntaxError, UnicodeError) as exc:
            raise UpdateError(f"staged Python file is invalid: {source.name}: {exc}") from exc
    version = _tree_version(stage / "roblox-bridge")
    if expected_version and _version_tuple(expected_version) != (0, 0, 0) and version != expected_version:
        raise UpdateError(f"staged version is {version}, expected {expected_version}")
    if smoke:
        healthy_version = _smoke_test_bridge(stage)
        if version != healthy_version:
            raise UpdateError("staged health version does not match its server version")
    return version


def _write_atomic_text(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f".arena-tmp-{os.getpid()}")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)


def _copy_atomic(source, destination, mode=None):
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + f".arena-tmp-{os.getpid()}")
    shutil.copyfile(source, temporary)
    if mode is not None:
        temporary.chmod(mode)
    os.replace(temporary, destination)


def install_stage(root, stage, managed_paths):
    """Install managed files with per-file backup and rollback; never delete user state."""
    root, stage = Path(root), Path(stage)
    managed = sorted({_safe_relative(path) for path in managed_paths if not _is_preserved(path)})
    previous = set()
    try:
        previous = {line.strip() for line in (root / MANAGED_FILES_FILE).read_text(encoding="utf-8").splitlines()
                    if line.strip() and not _is_preserved(line.strip())}
    except OSError:
        pass
    (root / "bridge_state" / "updates").mkdir(parents=True, exist_ok=True)
    backup = Path(tempfile.mkdtemp(prefix="backup-", dir=root / "bridge_state" / "updates"))
    touched = []
    try:
        for relative in managed:
            source = stage / Path(*PurePosixPath(relative).parts)
            if not source.is_file():
                raise UpdateError(f"staged file disappeared: {relative}")
            destination = root / Path(*PurePosixPath(relative).parts)
            if destination.is_file() and destination.read_bytes() == source.read_bytes():
                continue
            if destination.exists():
                saved = backup / "files" / Path(*PurePosixPath(relative).parts)
                saved.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(destination, saved)
            _copy_atomic(source, destination, source.stat().st_mode & 0o777)
            touched.append(relative)
        for relative in sorted(previous - set(managed)):
            destination = root / Path(*PurePosixPath(relative).parts)
            if not destination.is_file():
                continue
            saved = backup / "files" / Path(*PurePosixPath(relative).parts)
            saved.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(destination, saved)
            destination.unlink()
            touched.append(relative)
        _write_atomic_text(root / MANAGED_FILES_FILE, "\n".join(managed) + "\n")
    except Exception:
        for relative in reversed(touched):
            destination = root / Path(*PurePosixPath(relative).parts)
            saved = backup / "files" / Path(*PurePosixPath(relative).parts)
            if saved.is_file():
                _copy_atomic(saved, destination)
            elif destination.exists() and destination.is_file():
                destination.unlink()
        raise
    finally:
        shutil.rmtree(backup, ignore_errors=True)


def write_update_metadata(root, plan, version):
    payload = {
        "schema": 1, "repository": plan["repository"], "channel": plan.get("channel", "branch"),
        "revision": plan["latestRevision"], "version": version, "updated": int(time.time()),
    }
    _write_atomic_text(Path(root) / METADATA_FILE, json.dumps(payload, indent=2) + "\n")


def configure_mcp(http=False):
    command = [sys.executable, str(HERE / "setup.py"), "--install-only", "--write-mcp", "."]
    if http:
        base = input("Public bridge URL (for example https://mcp.example.com): ").strip().rstrip("/")
        if not re.match(r"^https://[a-z0-9.-]+(?::\d+)?$", base, re.I):
            print("Enter a complete HTTPS origin without a path.")
            return 2
        command.extend(["--mcp-transport", "http", "--public-url", base])
    return subprocess.run(command).returncode


def run_setup(extra=(), env=None):
    return subprocess.run([sys.executable, str(HERE / "setup.py"), *map(str, extra)],
                          cwd=str(HERE), env={**os.environ, **(env or {})}).returncode


def run_named_tunnel():
    token = getpass.getpass("Cloudflare named-tunnel token (input hidden): ").strip()
    if not token:
        print("No token entered.")
        return 2
    hostname = input(
        "Public hostname (optional; one you already routed to this tunnel in Cloudflare, "
        "e.g. mcp.yourdomain.com): "
    ).strip()
    if hostname and hostname.lower().endswith(("example.com", "example.org", "yourdomain.com")):
        print(f"'{hostname}' is a documentation placeholder, not a hostname you own.")
        print("Create a Public Hostname route in Cloudflare first (Networks -> Tunnels ->")
        print("your tunnel -> Public Hostname -> HTTP -> 127.0.0.1:8077), then re-run this")
        print("option with that hostname.")
        return 2
    extra = ["--tunnel"]
    # setup.py reads TUNNEL_TOKEN from its environment; the secret is never
    # exposed in the child command line or process listings.
    if hostname:
        extra.extend(["--tunnel-name", hostname])
    return run_setup(extra, env={"TUNNEL_TOKEN": token})


def run_cli(*args):
    return subprocess.run([sys.executable, str(HERE / "arena_studio.py"), *args], cwd=str(HERE)).returncode


def schedule_command(action="install", python=sys.executable, launcher=HERE / "arena_launcher.py"):
    launcher = Path(launcher).resolve()
    if action == "remove":
        return ["schtasks.exe", "/Delete", "/TN", UPDATE_TASK_NAME, "/F"]
    if action != "install":
        raise ValueError("schedule action must be install or remove")
    command = f'"{Path(python).resolve()}" "{launcher}" --update --schedule'
    return ["schtasks.exe", "/Create", "/TN", UPDATE_TASK_NAME, "/TR", command,
            "/SC", "HOURLY", "/MO", "6", "/F"]


def change_schedule(action, run=run_command):
    if platform.system() != "Windows":
        raise UpdateError("Windows Task Scheduler is available only on Windows")
    result = run(schedule_command(action), timeout=30)
    code = result.returncode if hasattr(result, "returncode") else 0
    if code:
        raise UpdateError((getattr(result, "stderr", "") or getattr(result, "stdout", "") or f"schtasks exited {code}").strip())
    return 0


def print_plan(plan):
    print(f"Source: {plan['source']}")
    print(f"Installed version: {plan.get('currentVersion', 'unknown')}")
    print(f"Available version: {plan.get('latestVersion', 'unknown')}")
    print(f"Current revision:  {plan.get('currentRevision') or '(unrecorded)'}")
    print(f"Latest revision:   {plan.get('latestRevision')}")
    print("Update available." if plan.get("updateAvailable") else "Already up to date.")


def print_menu():
    print(f"\nArena Roblox Bridge v{LAUNCHER_VERSION}")
    print("  1. Start local bridge")
    print("  2. Start Cloudflare quick tunnel")
    print("  3. Start named Cloudflare tunnel")
    print("  4. Start ngrok tunnel")
    print("  5. Install/update Studio plugin")
    print("  6. Configure stdio MCP (VS Code / Claude / Cursor)")
    print("  7. Configure HTTP MCP")
    print("  8. Run connection diagnostics")
    print("  9. Show tunnel status")
    print(" 10. Check for updates")
    print(" 11. Install updates now")
    print(" 12. Enable six-hour automatic updates")
    print(" 13. Disable automatic updates")
    print("  0. Exit")


def menu():
    actions = {
        "1": lambda: run_setup(), "2": lambda: run_setup(["--tunnel"]),
        "3": run_named_tunnel, "4": lambda: run_setup(["--tunnel", "--tunnel-flavor", "ngrok"]),
        "5": lambda: run_setup(["--install-only"]), "6": lambda: configure_mcp(False),
        "7": lambda: configure_mcp(True), "8": lambda: run_cli("doctor"),
        "9": lambda: run_cli("tunnel", "status"),
    }
    while True:
        print_menu()
        choice = input("Choose an option: ").strip()
        if choice == "0":
            return 0
        try:
            if choice in actions:
                actions[choice]()
            elif choice in ("10", "11"):
                updater = ArenaUpdater()
                plan = updater.check()
                if choice == "10":
                    print_plan(plan)
                elif plan["updateAvailable"]:
                    print_plan(plan)
                    if input("Install this update? [y/N]: ").strip().lower() in ("y", "yes"):
                        result = updater.apply(plan)
                        print("Update installed." if result.get("changed") else "Already up to date.")
                else:
                    print("Already up to date.")
            elif choice in ("12", "13"):
                change_schedule("install" if choice == "12" else "remove")
                print("Automatic updates enabled." if choice == "12" else "Automatic updates disabled.")
            else:
                print("Unknown option.")
        except (UpdateError, OSError, subprocess.SubprocessError) as exc:
            print(f"ERROR: {exc}")


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=f"Arena Bridge Launcher {LAUNCHER_VERSION}")
    parser.add_argument("--repo", default=DEFAULT_REPOSITORY, help="GitHub owner/repository")
    parser.add_argument("--channel", choices=("branch", "release"), help="ZIP update channel")
    parser.add_argument("--check-updates", action="store_true", help="Check and print update status")
    parser.add_argument("--update", "--auto-update", action="store_true", help="Check and install an update")
    parser.add_argument("--schedule", action="store_true", help="Quiet output suitable for Task Scheduler")
    parser.add_argument("--schedule-install", action="store_true", help="Enable six-hour Windows updates")
    parser.add_argument("--schedule-remove", action="store_true", help="Disable Windows updates")
    parser.add_argument("--json", action="store_true", help="Machine-readable update output")
    parser.add_argument("--local", action="store_true", help="Start the local bridge")
    parser.add_argument("--tunnel", action="store_true", help="Start a Cloudflare quick tunnel")
    parser.add_argument("--ngrok", action="store_true", help="Start an ngrok tunnel")
    parser.add_argument("--install-plugin", action="store_true", help="Install/update only the Studio plugin")
    parser.add_argument("--configure-mcp", action="store_true", help="Write stdio MCP configuration")
    parser.add_argument("--doctor", action="store_true", help="Run connection diagnostics")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        if args.schedule_install:
            change_schedule("install")
            print("Automatic updates enabled every six hours.")
            return 0
        if args.schedule_remove:
            change_schedule("remove")
            print("Automatic updates disabled.")
            return 0
        if args.check_updates or args.update:
            updater = ArenaUpdater(ROOT, args.repo, args.channel)
            plan = updater.check()
            result = updater.apply(plan) if args.update else plan
            if args.json:
                print(json.dumps(result, indent=2, sort_keys=True))
            elif not args.schedule:
                print_plan(result)
                if result.get("changed"):
                    print(f"Installed bridge v{result.get('installedVersion')}.")
            return 0
        if args.local:
            return run_setup()
        if args.tunnel:
            return run_setup(["--tunnel"])
        if args.ngrok:
            return run_setup(["--tunnel", "--tunnel-flavor", "ngrok"])
        if args.install_plugin:
            return run_setup(["--install-only"])
        if args.configure_mcp:
            return configure_mcp(False)
        if args.doctor:
            return run_cli("doctor")
        return menu()
    except (UpdateError, OSError, subprocess.SubprocessError, urllib.error.URLError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
