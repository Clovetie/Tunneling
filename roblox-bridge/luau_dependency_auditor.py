"""Bounded, source-redacted Luau module dependency graph audit for local folders."""
from __future__ import annotations

import math
import os
import re
import stat
import time
from pathlib import Path, PurePosixPath
from typing import Any

MAX_SOURCE_BYTES = 4 * 1024 * 1024
MAX_SINGLE_SOURCE_BYTES = 512 * 1024
MAX_DISCOVERY_ENTRIES = 20_000
MAX_DISCOVERY_DIRECTORIES = 5_000
MAX_DEPENDENCY_REFERENCES = 10_000
MAX_CYCLES_RETURNED = 100
MAX_CYCLE_MEMBERS_RETURNED = 25
LUA_SUFFIXES = frozenset((".lua", ".luau"))
SKIP_DIRECTORIES = frozenset((
    ".git", ".hg", ".svn", ".venv", "venv", "node_modules", "__pycache__",
    ".ruff_cache", ".pytest_cache", ".mypy_cache", "build", "dist", "target",
    "coverage", ".next", ".turbo",
))
_REQUIRE_START = re.compile(r"\brequire\s*\(", re.I)
_SCRIPT_PATH_TOKEN = re.compile(
    r"\.([A-Za-z_][A-Za-z0-9_]*)|:WaitForChild\s*\(\s*([\"'])([^\"']{1,100})\2\s*\)"
)


def _first_reason(current: str | None, proposed: str) -> str:
    return current or proposed


def discover_luau_files(root: Path, *, file_limit: int, deadline: float) -> dict[str, Any]:
    """Walk without following symlinks and cap both files and directory entries."""
    files: list[Path] = []
    directories: set[tuple[str, ...]] = {()}
    pending = [root]
    entries_seen = 0
    directories_seen = 0
    skipped_symlinks = 0
    unreadable_directories = 0
    truncated_reason = None

    while pending:
        if time.monotonic() >= deadline:
            truncated_reason = _first_reason(truncated_reason, "time_budget")
            break
        current = pending.pop()
        directories_seen += 1
        if directories_seen > MAX_DISCOVERY_DIRECTORIES:
            truncated_reason = _first_reason(truncated_reason, "directory_limit")
            break
        try:
            collected: list[tuple[str, str, Path]] = []
            with os.scandir(current) as iterator:
                for entry in iterator:
                    if time.monotonic() >= deadline:
                        truncated_reason = _first_reason(truncated_reason, "time_budget")
                        break
                    if entries_seen >= MAX_DISCOVERY_ENTRIES:
                        truncated_reason = _first_reason(truncated_reason, "entry_limit")
                        break
                    entries_seen += 1
                    try:
                        if entry.is_symlink():
                            skipped_symlinks += 1
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if entry.name in SKIP_DIRECTORIES:
                                continue
                            collected.append((entry.name, "directory", Path(entry.path)))
                        elif (entry.is_file(follow_symlinks=False) and
                              Path(entry.name).suffix.lower() in LUA_SUFFIXES):
                            collected.append((entry.name, "file", Path(entry.path)))
                    except OSError:
                        unreadable_directories += 1
            collected.sort(key=lambda item: (item[0], item[1]))
        except OSError:
            unreadable_directories += 1
            continue

        child_directories = []
        for _, kind, path in collected:
            if kind == "directory":
                rel = path.relative_to(root).parts
                if len(directories) >= MAX_DISCOVERY_DIRECTORIES and rel not in directories:
                    truncated_reason = _first_reason(truncated_reason, "directory_limit")
                    break
                directories.add(rel)
                child_directories.append(path)
            else:
                if len(files) >= file_limit:
                    truncated_reason = _first_reason(truncated_reason, "file_limit")
                    break
                files.append(path)

        if truncated_reason in ("time_budget", "entry_limit", "file_limit", "directory_limit"):
            break
        pending.extend(reversed(child_directories))

    return {
        "files": files,
        "directories": directories,
        "skippedSymlinks": skipped_symlinks,
        "unreadableDirectories": unreadable_directories,
        "truncatedReason": truncated_reason,
        "entriesSeen": entries_seen,
        "directoriesSeen": directories_seen,
    }


def _file_node(path: Path, root: Path) -> dict[str, Any]:
    rel = PurePosixPath(path.relative_to(root).as_posix())
    suffix = rel.suffix.lower()
    stem = rel.name[:-len(suffix)]
    kind = "ModuleScript"
    node_name = stem
    if stem.lower().endswith(".server"):
        node_name = stem[:-7]
        kind = "Script"
    elif stem.lower().endswith(".client"):
        node_name = stem[:-7]
        kind = "LocalScript"

    if stem.lower() == "init" and rel.parent != PurePosixPath("."):
        node_path = tuple(rel.parent.parts)
        node_name = rel.parent.name
    else:
        node_path = tuple(rel.parent.parts) + (node_name,)
    return {
        "path": rel.as_posix(),
        "nodePath": node_path,
        "parentPath": node_path[:-1],
        "name": node_name,
        "className": kind,
        "source": None,
        "isDirectory": False,
    }


def _directory_node(path: tuple[str, ...]) -> dict[str, Any]:
    return {
        "path": PurePosixPath(*path).as_posix(),
        "nodePath": path,
        "parentPath": path[:-1],
        "name": path[-1],
        "className": "Folder",
        "source": None,
        "isDirectory": True,
    }


def _extract_requires(line: str):
    """Yield bounded same-line require expressions; this intentionally is not a Luau parser."""
    for match in _REQUIRE_START.finditer(line):
        start = match.end()
        depth = 1
        quote = None
        escaped = False
        expression = None
        end_limit = min(len(line), start + 2048)
        for position in range(start, end_limit):
            char = line[position]
            if quote is not None:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == quote:
                    quote = None
                continue
            if char in ("'", '"'):
                quote = char
            elif char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0:
                    raw = line[start:position].strip()
                    expression = raw if len(raw) <= 1024 else None
                    break
        yield expression, match.start() + 1


def _lookup_child(children: dict, parent_path: tuple[str, ...], name: str):
    candidates = children.get(parent_path, {}).get(name, [])
    if not candidates:
        return "unresolved", None
    if len(candidates) > 1:
        return "ambiguous", None
    return "found", candidates[0]


def _resolve_expression(expression: str | None, caller: dict, children: dict, nodes_by_path: dict):
    if expression is None:
        return "dynamic", None
    if re.fullmatch(r"[0-9]{1,20}", expression):
        return "external", expression
    if expression == "script":
        target = caller
    elif not expression.startswith("script"):
        return "dynamic", None
    else:
        current_path = caller["nodePath"]
        offset = len("script")
        target = None
        while offset < len(expression):
            token = _SCRIPT_PATH_TOKEN.match(expression, offset)
            if token is None:
                return "dynamic", None
            offset = token.end()
            if token.group(1) is not None:
                part = token.group(1)
            else:
                part = token.group(3)
            if part == "Parent" and token.group(1) is not None:
                if not current_path:
                    return "unresolved", None
                current_path = current_path[:-1]
                target = None
            else:
                status, target = _lookup_child(children, current_path, part)
                if status != "found":
                    return status, None
                current_path = target["nodePath"]
        if target is None:
            candidates = nodes_by_path.get(current_path, [])
            if not candidates:
                return "unresolved", None
            if len(candidates) > 1:
                return "ambiguous", None
            target = candidates[0]

    if target.get("className") != "ModuleScript":
        return "not_module", target
    return "resolved", target


def _strongly_connected_components(graph: dict[str, set[str]]) -> list[list[str]]:
    """Iterative Kosaraju pass; avoids recursion on adversarially deep module graphs."""
    ordered_graph = {node: tuple(sorted(neighbors)) for node, neighbors in graph.items()}
    visited = set()
    order = []
    for start in sorted(ordered_graph):
        if start in visited:
            continue
        visited.add(start)
        stack = [(start, 0)]
        while stack:
            node, index = stack[-1]
            neighbors = ordered_graph.get(node, ())
            if index < len(neighbors):
                neighbor = neighbors[index]
                stack[-1] = (node, index + 1)
                if neighbor not in visited:
                    visited.add(neighbor)
                    stack.append((neighbor, 0))
            else:
                order.append(node)
                stack.pop()

    reverse = {node: set() for node in graph}
    for node, neighbors in graph.items():
        for neighbor in neighbors:
            if neighbor in reverse:
                reverse[neighbor].add(node)
    assigned = set()
    components = []
    for start in reversed(order):
        if start in assigned:
            continue
        component = []
        stack = [start]
        assigned.add(start)
        while stack:
            node = stack.pop()
            component.append(node)
            for neighbor in sorted(reverse.get(node, ()), reverse=True):
                if neighbor not in assigned:
                    assigned.add(neighbor)
                    stack.append(neighbor)
        if len(component) > 1 or start in graph.get(start, set()):
            components.append(sorted(component))
    components.sort(key=lambda component: (component[0], len(component)))
    return components


def audit_luau_module_graph(root: Path, *, file_limit: int = 500, cursor: int = 0,
                            limit: int = 100, time_budget_seconds: float = 20.0) -> dict:
    """Audit a local Luau directory without returning source or absolute paths."""
    if isinstance(file_limit, bool) or not isinstance(file_limit, int) or not 1 <= file_limit <= 1000:
        raise ValueError("maxFiles must be an integer between 1 and 1000")
    if isinstance(cursor, bool) or not isinstance(cursor, int) or not 0 <= cursor <= 100_000:
        raise ValueError("cursor must be an integer between 0 and 100000")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
        raise ValueError("limit must be an integer between 1 and 200")
    if isinstance(time_budget_seconds, bool) or not isinstance(time_budget_seconds, (int, float)):
        raise ValueError("timeBudgetSeconds must be a finite number between 1 and 30")
    try:
        time_budget_seconds = float(time_budget_seconds)
    except (OverflowError, ValueError) as exc:
        raise ValueError("timeBudgetSeconds must be a finite number between 1 and 30") from exc
    if not math.isfinite(time_budget_seconds) or not 1 <= time_budget_seconds <= 30:
        raise ValueError("timeBudgetSeconds must be a finite number between 1 and 30")

    root = Path(root).resolve()
    if not root.is_dir():
        raise ValueError("localDir must be an existing directory")
    started = time.monotonic()
    deadline = started + float(time_budget_seconds)
    discovery = discover_luau_files(root, file_limit=file_limit, deadline=deadline)
    nodes = []
    source_bytes = 0
    files_scanned = 0
    oversize_files = 0
    unreadable_files = 0
    truncated_reason = discovery["truncatedReason"]

    file_nodes = [_file_node(path, root) for path in discovery["files"]]
    init_paths = {node["nodePath"] for node in file_nodes
                  if PurePosixPath(node["path"]).stem.lower() == "init" and
                  PurePosixPath(node["path"]).parent != PurePosixPath(".")}
    for directory in sorted(discovery["directories"], key=lambda item: (len(item), item)):
        if directory and directory not in init_paths:
            nodes.append(_directory_node(directory))
    nodes.extend(file_nodes)

    for node, path in zip(file_nodes, discovery["files"], strict=True):
        if time.monotonic() >= deadline:
            truncated_reason = _first_reason(truncated_reason, "time_budget")
            break
        descriptor = None
        try:
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            descriptor = os.open(path, flags)
            with os.fdopen(descriptor, "rb") as source_file:
                descriptor = None
                metadata = os.fstat(source_file.fileno())
                if not stat.S_ISREG(metadata.st_mode):
                    unreadable_files += 1
                    continue
                if metadata.st_size > MAX_SINGLE_SOURCE_BYTES:
                    oversize_files += 1
                    truncated_reason = _first_reason(truncated_reason, "file_size_limit")
                    continue
                if source_bytes + metadata.st_size > MAX_SOURCE_BYTES:
                    truncated_reason = _first_reason(truncated_reason, "source_byte_budget")
                    break
                raw = source_file.read(MAX_SINGLE_SOURCE_BYTES + 1)
        except OSError:
            unreadable_files += 1
            continue
        finally:
            if descriptor is not None:
                os.close(descriptor)
        if len(raw) > MAX_SINGLE_SOURCE_BYTES:
            oversize_files += 1
            truncated_reason = _first_reason(truncated_reason, "file_size_limit")
            continue
        if source_bytes + len(raw) > MAX_SOURCE_BYTES:
            truncated_reason = _first_reason(truncated_reason, "source_byte_budget")
            break
        source_bytes += len(raw)
        try:
            node["source"] = raw.decode("utf-8")
        except UnicodeDecodeError:
            unreadable_files += 1
            continue
        files_scanned += 1

    children: dict[tuple[str, ...], dict[str, list[dict]]] = {}
    nodes_by_path: dict[tuple[str, ...], list[dict]] = {}
    for node in nodes:
        children.setdefault(node["parentPath"], {}).setdefault(node["name"], []).append(node)
        nodes_by_path.setdefault(node["nodePath"], []).append(node)
    # A synthetic project root gives direct `script.Parent` traversals a clear,
    # non-module target without exposing the selected absolute directory.
    root_node = {"path": ".", "nodePath": (), "parentPath": None,
                 "name": root.name or "Project", "className": "Folder",
                 "source": None, "isDirectory": True}
    nodes_by_path.setdefault((), []).append(root_node)

    references = []
    graph: dict[str, set[str]] = {
        node["path"]: set() for node in file_nodes if node["className"] == "ModuleScript"
    }
    for node in file_nodes:
        source = node.get("source")
        if not isinstance(source, str):
            continue
        for line_number, line in enumerate(source.splitlines(), start=1):
            if time.monotonic() >= deadline:
                truncated_reason = _first_reason(truncated_reason, "time_budget")
                break
            for expression, column in _extract_requires(line):
                if len(references) >= MAX_DEPENDENCY_REFERENCES:
                    truncated_reason = _first_reason(truncated_reason, "reference_limit")
                    break
                status, target = _resolve_expression(expression, node, children, nodes_by_path)
                row = {"callerPath": node["path"], "line": line_number,
                       "column": column, "status": status}
                if status == "external":
                    row["externalAssetId"] = target
                elif status in ("resolved", "not_module") and target is not None:
                    row["moduleName"] = target["name"]
                    row["targetPath"] = target["path"]
                references.append(row)
                if (status == "resolved" and target is not None and
                        node["className"] == "ModuleScript" and target["path"] in graph):
                    graph[node["path"]].add(target["path"])
            if truncated_reason == "reference_limit":
                break
        if truncated_reason == "reference_limit":
            break
        if truncated_reason == "time_budget":
            break

    references.sort(key=lambda row: (row["callerPath"], row["line"], row["column"], row["status"]))
    total_references = len(references)
    page = references[cursor:cursor + limit]
    next_cursor = cursor + len(page)
    counts = {status: sum(1 for row in references if row["status"] == status)
              for status in ("resolved", "ambiguous", "unresolved", "not_module", "external", "dynamic")}
    cycles = _strongly_connected_components(graph)
    cycle_rows = [{"members": component[:MAX_CYCLE_MEMBERS_RETURNED],
                   "memberCount": len(component),
                   "membersTruncated": len(component) > MAX_CYCLE_MEMBERS_RETURNED}
                  for component in cycles[:MAX_CYCLES_RETURNED]
    ]
    all_files_scanned = files_scanned == len(file_nodes) and not unreadable_files and not oversize_files
    complete = (truncated_reason is None and all_files_scanned and
                discovery["unreadableDirectories"] == 0 and
                discovery["skippedSymlinks"] == 0)
    return {
        "ok": True,
        "coverage": {
            "filesSelected": len(file_nodes), "filesScanned": files_scanned,
            "moduleScripts": sum(1 for node in file_nodes if node["className"] == "ModuleScript"),
            "sourceBytes": source_bytes, "maxSourceBytes": MAX_SOURCE_BYTES,
            "oversizeFiles": oversize_files, "unreadableFiles": unreadable_files,
            "unreadableDirectories": discovery["unreadableDirectories"],
            "skippedSymlinks": discovery["skippedSymlinks"],
            "directoryEntriesVisited": discovery["entriesSeen"],
            "complete": complete, "truncatedReason": truncated_reason,
        },
        "summary": {
            "totalRequires": total_references, **counts,
            "moduleCycles": len(cycles), "cyclesReturned": len(cycle_rows),
            "cyclesTruncated": len(cycles) > MAX_CYCLES_RETURNED,
            "returned": len(page), "cursor": cursor,
            "nextCursor": next_cursor if next_cursor < total_references else None,
            "cycleAnalysisComplete": complete,
        },
        "dependencies": page,
        "cycles": cycle_rows,
        "limits": [
            "Discovery is capped at 1,000 files, 5,000 directories and 20,000 directory entries; source is capped at 4 MiB and 512 KiB per file.",
            "Dependency analysis is capped at 10,000 references and 30 seconds; pages contain at most 200 references.",
            "Only simple same-line script-relative paths are resolved; `WaitForChild` with a quoted literal is supported.",
            "Comments and strings may produce false positives; multiline and dynamic requires are not fully parsed.",
            "No source text, absolute path, or file contents are returned. This is not Luau compilation or runtime proof.",
        ],
    }
