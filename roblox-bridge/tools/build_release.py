#!/usr/bin/env python3
"""Build and verify the curated source distribution from the current Git worktree.

Only explicitly selected tracked paths are packaged. Ignored tokens, local
configuration, symlinks, and runtime state are never picked up.
"""
import argparse
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[2]
PREFIX = "arena-roblox-bridge/"
ROOT_FILES = (
    "AGENTS.md",
    "CONNECT.md",
    "LICENSE",
    "Makefile",
    "README.md",
    "THIRD_PARTY_LICENSES.md",
    "pyproject.toml",
    ".mcp.json.example",
    "Start Arena Bridge.cmd",
    "Update Arena Bridge.cmd",
    "roblox-bridge/arena_launcher.py",
    "roblox-bridge/test_launcher.py",
)
BRIDGE_TOOLS = (
    "roblox-bridge/tools/build_release.py",
    "roblox-bridge/tools/check_globals.sh",
    "roblox-bridge/tools/dashboard_harness.js",
    "roblox-bridge/tools/fix-perms.sh",
    "roblox-bridge/tools/install_luau_linux.sh",
    "roblox-bridge/tools/install_luau_windows.ps1",
    "roblox-bridge/tools/luau-analyze",
    "roblox-bridge/tools/luau-compile",
    "roblox-bridge/tools/seed_agent_bus.py",
    "roblox-bridge/tools/start_named_tunnel.ps1",
)
ROOT_TOOLS_EXTRA = (
    "tools/check_lint.sh",
    "tools/check_secrets.sh",
    "tools/lint_ble_baseline.txt",
)
FORBIDDEN_ARCHIVE_NAME = re.compile(
    r"(^|/)(bridge\.token|tokens\.json|\.mcp\.json|bus\.json|\.env|.*\.key|.*\.pem)$",
    re.I,
)


def selected_files():
    result = subprocess.check_output(
        [
            "git", "ls-files", "-z", "--",
            "roblox-bridge", "roblox-kit", ".claude/skills", "docs", "tools", "jobs",
            *ROOT_FILES,
        ],
        cwd=ROOT,
    )
    tracked = [p.decode("utf-8") for p in result.split(b"\0") if p]
    chosen = set()
    for path in tracked:
        if FORBIDDEN_ARCHIVE_NAME.search(path):
            continue
        parts = Path(path).parts
        if path in ROOT_FILES and path.startswith("roblox-bridge/"):
            chosen.add(path)
        elif path in ROOT_FILES:
            chosen.add(path)
        elif path.startswith(("roblox-kit/", ".claude/skills/")):
            chosen.add(path)
        elif path.startswith("docs/") and path.endswith(".md"):
            chosen.add(path)
        elif path.startswith("tools/") and len(parts) == 2 and (path.endswith(".py") or path in ROOT_TOOLS_EXTRA):
            chosen.add(path)
        elif path in ("jobs/measure_tunnel_latency.py", "jobs/live_acceptance.py", "jobs/drill_studio_kill.py"):
            chosen.add(path)
        elif path.startswith("roblox-bridge/"):
            if len(parts) == 2 and (
                path.endswith(".py")
                or parts[-1] in ("README.md", "CHANGELOG.md", "ArenaBridge.lua", "ab.ps1", "poses.json")
            ):
                chosen.add(path)
            elif path.startswith("roblox-bridge/static/") and len(parts) == 3:
                chosen.add(path)
            elif path.startswith("roblox-bridge/docs/") and path.endswith(".md"):
                chosen.add(path)
            elif path in BRIDGE_TOOLS:
                chosen.add(path)
    for rel in sorted(chosen):
        path = ROOT / rel
        if not path.is_file() or any(
            (ROOT / Path(*Path(rel).parts[:i])).is_symlink() for i in range(1, len(Path(rel).parts) + 1)
        ):
            raise ValueError(f"Missing or symlinked distribution input: {rel}")
        yield rel, path


def build(output):
    output = Path(output).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    entries = list(selected_files())
    entries.insert(0, ("START_HERE.md", ROOT / "roblox-bridge/docs/RELEASE.md"))
    hashes = []
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for rel, source in entries:
            data = source.read_bytes()
            info = zipfile.ZipInfo(PREFIX + rel, (2020, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = ((0o100755 if os.access(source, os.X_OK) else 0o100644) << 16)
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, data)
            hashes.append(f"{hashlib.sha256(data).hexdigest()}  {rel}")
        info = zipfile.ZipInfo(PREFIX + "MANIFEST.sha256", (2020, 1, 1, 0, 0, 0))
        info.create_system = 3
        info.external_attr = 0o100644 << 16
        info.compress_type = zipfile.ZIP_DEFLATED
        archive.writestr(info, "\n".join(hashes) + "\n")
    digest = hashlib.sha256(output.read_bytes()).hexdigest()
    checksum = output.with_name(output.name + ".sha256")
    checksum.write_text(f"{digest}  {output.name}\n", encoding="utf-8")
    print(f"Built {output} ({len(entries)} files); SHA-256 {digest}")
    return output


def verify(archive_path):
    """Verify archive sidecar SHA-256, internal MANIFEST.sha256, safe paths, and zero credentials."""
    archive_path = Path(archive_path).resolve()
    sidecar = archive_path.with_name(archive_path.name + ".sha256")
    actual_zip_sha = hashlib.sha256(archive_path.read_bytes()).hexdigest()
    if sidecar.is_file():
        recorded = sidecar.read_text(encoding="utf-8").strip().split()[0]
        if recorded != actual_zip_sha:
            raise ValueError(f"Archive SHA-256 mismatch: sidecar={recorded} actual={actual_zip_sha}")
    manifest_name = PREFIX + "MANIFEST.sha256"
    with zipfile.ZipFile(archive_path, "r") as zf:
        names = zf.namelist()
        if manifest_name not in names:
            raise ValueError("Archive missing MANIFEST.sha256")
        for name in names:
            if not name.startswith(PREFIX) or ".." in Path(name).parts or name.startswith("/"):
                raise ValueError(f"Unsafe archive entry path: {name}")
            rel = name[len(PREFIX):]
            if FORBIDDEN_ARCHIVE_NAME.search(rel):
                raise ValueError(f"Forbidden credential/state file in archive: {rel}")
        expected = {}
        for line in zf.read(manifest_name).decode("utf-8").splitlines():
            if not line.strip():
                continue
            digest, rel = line.split("  ", 1)
            expected[rel] = digest
        content_rels = sorted(n[len(PREFIX):] for n in names if n != manifest_name)
        if sorted(expected) != content_rels:
            missing = sorted(set(expected) - set(content_rels))
            extra = sorted(set(content_rels) - set(expected))
            raise ValueError(f"MANIFEST.sha256 file mismatch (missing={missing[:5]}, extra={extra[:5]})")
        for rel, want in expected.items():
            got = hashlib.sha256(zf.read(PREFIX + rel)).hexdigest()
            if got != want:
                raise ValueError(f"Checksum mismatch for {rel}")
    print(f"Verified {archive_path} ({len(expected)} files); SHA-256 {actual_zip_sha}")
    return {"ok": True, "files": len(expected), "sha256": actual_zip_sha, "sidecarChecked": sidecar.is_file()}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", default=str(ROOT / "release-artifacts" / "arena-roblox-bridge.zip"))
    parser.add_argument("--verify", action="store_true", help="Verify an existing archive instead of building it")
    parser.add_argument("--verify-after", action="store_true", help="Verify the archive immediately after building")
    args = parser.parse_args()
    try:
        if args.verify:
            verify(args.output)
        else:
            out = build(args.output)
            if args.verify_after:
                verify(out)
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
