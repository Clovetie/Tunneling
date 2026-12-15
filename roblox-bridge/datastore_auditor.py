"""Bounded, source-redacted heuristics for common Roblox DataStore call risks."""
from __future__ import annotations

from collections import deque
import math
import os
import re
import stat
import time
from pathlib import Path
from typing import Any

from luau_api_auditor import _TimeBudgetExceeded, _lex_line
from luau_dependency_auditor import (
    MAX_DISCOVERY_DIRECTORIES,
    MAX_DISCOVERY_ENTRIES,
    MAX_SINGLE_SOURCE_BYTES,
    MAX_SOURCE_BYTES,
    discover_luau_files,
)

MAX_FILES = 1_000
DEFAULT_FILE_LIMIT = 500
MAX_CALLS = 10_000
MAX_FINDINGS = 10_000
MAX_PAGE_SIZE = 200
MAX_CURSOR = 100_000
MAX_TIME_BUDGET_SECONDS = 30
_STORE_OPERATIONS = frozenset((
    "GetAsync", "SetAsync", "UpdateAsync", "IncrementAsync", "RemoveAsync",
    "GetVersionAsync", "ListVersionsAsync", "ListKeysAsync", "GetSortedAsync",
))
_PROTECTED_CALLS = frozenset(("pcall", "xpcall"))
_PROTECTED_NAMES = frozenset(("store", "ordered", "names", "user_store", "player_store", "name_store"))
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


class _CallLimitReached(Exception):
    pass


class _FindingLimitReached(Exception):
    pass


def _finite_number(value: Any, name: str, minimum: float, maximum: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number between {minimum:g} and {maximum:g}")
    try:
        number = float(value)
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite number between {minimum:g} and {maximum:g}") from exc
    if not math.isfinite(number) or not minimum <= number <= maximum:
        raise ValueError(f"{name} must be a finite number between {minimum:g} and {maximum:g}")
    return number


def _looks_like_store(receiver: str) -> bool:
    normalized = _CAMEL_BOUNDARY.sub("_", receiver).lower()
    compact = normalized.replace("_", "")
    if normalized in _PROTECTED_NAMES or "datastore" in compact:
        return True
    # Avoid flagging common wrapper objects such as ProfileStore:GetAsync().
    return normalized.endswith("_store") and "profile" not in normalized


def _finding(path: str, token: tuple[str, str, int, int], method: str,
             rule_id: str) -> dict[str, Any]:
    if rule_id == "RBXDS001":
        return {
            "path": path,
            "line": token[2],
            "column": token[3],
            "ruleId": rule_id,
            "method": method,
            "severity": "warning",
            "message": "This store-like API call is not syntactically inside pcall/xpcall; DataStore failures can throw.",
            "suggestion": "Use pcall/xpcall and explicitly handle success, failure, retry, and fallback behavior.",
        }
    return {
        "path": path,
        "line": token[2],
        "column": token[3],
        "ruleId": rule_id,
        "method": method,
        "severity": "info",
        "message": "SetAsync replaces the stored value; review whether concurrent servers can overwrite each other's updates.",
        "suggestion": "Use UpdateAsync only when an atomic transform or session-ownership policy is needed; verify the concurrency model.",
    }


def _scan_source(source: str, path: str, deadline: float,
                 findings: list[dict[str, Any]], operations: dict[str, int],
                 counters: dict[str, int]) -> None:
    lexical_state: dict[str, str | None] = {"commentEnd": None, "stringEnd": None}
    history: deque[tuple[str, str, int, int]] = deque(maxlen=4)
    paren_stack: list[bool] = []
    protected_depth = 0
    pending_call: tuple[str, str, tuple[str, str, int, int]] | None = None

    for line_number, line in enumerate(source.splitlines(), start=1):
        if time.monotonic() >= deadline:
            raise _TimeBudgetExceeded
        for token in _lex_line(line, line_number, lexical_state, deadline):
            if pending_call is not None:
                method, receiver, method_token = pending_call
                if token[0] == "symbol" and token[1] == "(":
                    if counters["calls"] >= MAX_CALLS:
                        raise _CallLimitReached
                    counters["calls"] += 1
                    operations[method] = operations.get(method, 0) + 1
                    if protected_depth:
                        counters["protected"] += 1
                    else:
                        counters["unprotected"] += 1
                        if len(findings) >= MAX_FINDINGS:
                            raise _FindingLimitReached
                        findings.append(_finding(path, method_token, method, "RBXDS001"))
                    if method == "SetAsync":
                        if len(findings) >= MAX_FINDINGS:
                            raise _FindingLimitReached
                        findings.append(_finding(path, method_token, method, "RBXDS002"))
                pending_call = None

            if token[0] == "identifier" and token[1] in _STORE_OPERATIONS:
                if (len(history) >= 2 and history[-1][0] == "symbol" and history[-1][1] in (".", ":")
                        and history[-2][0] == "identifier"):
                    receiver = history[-2][1]
                    is_method_definition = (len(history) >= 3 and history[-3][0] == "identifier"
                                            and history[-3][1] == "function")
                    if _looks_like_store(receiver) and not is_method_definition:
                        pending_call = (token[1], receiver, token)

            if token[0] == "symbol" and token[1] == "(":
                previous = history[-1] if history else None
                before_previous = history[-2] if len(history) >= 2 else None
                is_protected_call = (
                    previous is not None and previous[0] == "identifier" and
                    previous[1] in _PROTECTED_CALLS and
                    (before_previous is None or before_previous[1] not in (".", ":"))
                )
                paren_stack.append(is_protected_call)
                if is_protected_call:
                    protected_depth += 1
            elif token[0] == "symbol" and token[1] == ")" and paren_stack:
                if paren_stack.pop():
                    protected_depth = max(0, protected_depth - 1)
            history.append(token)


def audit_datastore_safety(root: Path, *, file_limit: int = DEFAULT_FILE_LIMIT,
                           cursor: int = 0, limit: int = 100,
                           time_budget_seconds: float = 20.0) -> dict[str, Any]:
    """Flag selected local DataStore call risks; this is not a Luau type checker."""
    if isinstance(file_limit, bool) or not isinstance(file_limit, int) or not 1 <= file_limit <= MAX_FILES:
        raise ValueError("maxFiles must be an integer between 1 and 1000")
    if isinstance(cursor, bool) or not isinstance(cursor, int) or not 0 <= cursor <= MAX_CURSOR:
        raise ValueError("cursor must be an integer between 0 and 100000")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_PAGE_SIZE:
        raise ValueError("limit must be an integer between 1 and 200")
    time_budget_seconds = _finite_number(time_budget_seconds, "timeBudgetSeconds", 1, MAX_TIME_BUDGET_SECONDS)

    root = Path(root).resolve()
    if not root.is_dir():
        raise ValueError("localDir must be an existing directory")
    started = time.monotonic()
    deadline = started + time_budget_seconds
    discovery = discover_luau_files(root, file_limit=file_limit, deadline=deadline)
    findings: list[dict[str, Any]] = []
    operations: dict[str, int] = {}
    counters = {"calls": 0, "protected": 0, "unprotected": 0}
    source_bytes = 0
    files_scanned = 0
    oversize_files = 0
    unreadable_files = 0
    truncated_reason = discovery["truncatedReason"]

    for path in discovery["files"]:
        if time.monotonic() >= deadline:
            truncated_reason = truncated_reason or "time_budget"
            break
        descriptor = None
        try:
            descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(descriptor, "rb") as source_file:
                descriptor = None
                metadata = os.fstat(source_file.fileno())
                if not stat.S_ISREG(metadata.st_mode):
                    unreadable_files += 1
                    continue
                if metadata.st_size > MAX_SINGLE_SOURCE_BYTES:
                    oversize_files += 1
                    truncated_reason = truncated_reason or "file_size_limit"
                    continue
                if source_bytes + metadata.st_size > MAX_SOURCE_BYTES:
                    truncated_reason = truncated_reason or "source_byte_budget"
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
            truncated_reason = truncated_reason or "file_size_limit"
            continue
        if source_bytes + len(raw) > MAX_SOURCE_BYTES:
            truncated_reason = truncated_reason or "source_byte_budget"
            break
        source_bytes += len(raw)
        try:
            source = raw.decode("utf-8")
        except UnicodeDecodeError:
            unreadable_files += 1
            continue
        files_scanned += 1
        try:
            _scan_source(source, path.relative_to(root).as_posix(), deadline,
                         findings, operations, counters)
        except _TimeBudgetExceeded:
            truncated_reason = truncated_reason or "time_budget"
        except _CallLimitReached:
            truncated_reason = truncated_reason or "call_limit"
        except _FindingLimitReached:
            truncated_reason = truncated_reason or "finding_limit"
        if truncated_reason in ("time_budget", "call_limit", "finding_limit"):
            break

    findings.sort(key=lambda row: (row["path"], row["line"], row["column"], row["ruleId"]))
    total_findings = len(findings)
    page = findings[cursor:cursor + limit]
    next_cursor = cursor + len(page)
    all_files_scanned = files_scanned == len(discovery["files"]) and not unreadable_files and not oversize_files
    complete = (truncated_reason is None and all_files_scanned and
                discovery["unreadableDirectories"] == 0 and discovery["skippedSymlinks"] == 0)
    return {
        "ok": True,
        "ruleset": "arena-roblox-datastore-safety/1",
        "coverage": {
            "filesSelected": len(discovery["files"]),
            "filesScanned": files_scanned,
            "sourceBytes": source_bytes,
            "maxSourceBytes": MAX_SOURCE_BYTES,
            "maxSingleSourceBytes": MAX_SINGLE_SOURCE_BYTES,
            "callsAnalyzed": counters["calls"],
            "protectedCalls": counters["protected"],
            "unprotectedCalls": counters["unprotected"],
            "oversizeFiles": oversize_files,
            "unreadableFiles": unreadable_files,
            "unreadableDirectories": discovery["unreadableDirectories"],
            "skippedSymlinks": discovery["skippedSymlinks"],
            "directoryEntriesVisited": discovery["entriesSeen"],
            "complete": complete,
            "truncatedReason": truncated_reason,
        },
        "summary": {
            "operationsByMethod": dict(sorted(operations.items())),
            "totalFindings": total_findings,
            "findingsByRule": {
                "RBXDS001": sum(row["ruleId"] == "RBXDS001" for row in findings),
                "RBXDS002": sum(row["ruleId"] == "RBXDS002" for row in findings),
            },
            "returned": len(page),
            "cursor": cursor,
            "nextCursor": next_cursor if next_cursor < total_findings else None,
        },
        "findings": page,
        "limits": [
            f"Discovery is capped at {MAX_FILES} files, {MAX_DISCOVERY_DIRECTORIES} directories and {MAX_DISCOVERY_ENTRIES} directory entries; source at {MAX_SOURCE_BYTES} bytes total and {MAX_SINGLE_SOURCE_BYTES} bytes per file.",
            f"Store call sites are capped at {MAX_CALLS}, findings at {MAX_FINDINGS}, each page at {MAX_PAGE_SIZE}, and analysis at {MAX_TIME_BUDGET_SECONDS} seconds.",
            "Only direct method calls with store-like receiver names are recognized; dynamic aliases and other receiver names can be missed.",
            "pcall/xpcall protection is a syntactic containment heuristic; shadowed names and wrappers are not type-resolved.",
            "SetAsync is flagged for concurrency review, not as universally incorrect; assess the game's ownership and merge model.",
            "No source, literal keys, or absolute paths are returned; validate results with Luau analysis and isolated Studio tests.",
        ],
    }
