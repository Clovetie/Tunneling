"""Bounded, source-redacted audit of selected legacy Roblox API patterns."""
from __future__ import annotations

from collections import deque
import math
import os
import stat
import time
from pathlib import Path
from typing import Any

from luau_dependency_auditor import (
    MAX_DISCOVERY_DIRECTORIES,
    MAX_DISCOVERY_ENTRIES,
    MAX_SINGLE_SOURCE_BYTES,
    MAX_SOURCE_BYTES,
    discover_luau_files,
)

MAX_FILES = 1_000
DEFAULT_FILE_LIMIT = 500
MAX_FINDINGS = 10_000
MAX_PAGE_SIZE = 200
MAX_CURSOR = 100_000
MAX_TIME_BUDGET_SECONDS = 30

_GLOBAL_CALL_RULES = {
    "wait": {
        "ruleId": "RBXAPI001", "api": "wait()", "replacement": "task.wait()",
        "message": "The legacy global wait() scheduler is imprecise; prefer task.wait().",
    },
    "spawn": {
        "ruleId": "RBXAPI002", "api": "spawn()", "replacement": "task.spawn()",
        "message": "The legacy global spawn() scheduler is deprecated; prefer task.spawn().",
    },
    "delay": {
        "ruleId": "RBXAPI003", "api": "delay()", "replacement": "task.delay()",
        "message": "The legacy global delay() scheduler is deprecated; prefer task.delay().",
    },
    "tick": {
        "ruleId": "RBXAPI004", "api": "tick()",
        "replacement": "os.clock() for elapsed time; DateTime.now() for wall-clock time",
        "message": "tick() is deprecated; choose a clock whose semantics match the use.",
    },
}

_METHOD_RULES = {
    "SetPrimaryPartCFrame": {
        "ruleId": "RBXAPI005", "api": "Model:SetPrimaryPartCFrame()",
        "replacement": "Model:PivotTo()",
        "message": "SetPrimaryPartCFrame is deprecated; PivotTo works without a PrimaryPart.",
    },
    "GetPrimaryPartCFrame": {
        "ruleId": "RBXAPI006", "api": "Model:GetPrimaryPartCFrame()",
        "replacement": "Model:GetPivot()",
        "message": "GetPrimaryPartCFrame is deprecated; use GetPivot for the model pivot.",
    },
    "FindPartOnRay": {
        "ruleId": "RBXAPI007", "api": "FindPartOnRay()",
        "replacement": "Workspace:Raycast() with RaycastParams",
        "message": "The legacy ray query is deprecated; migrate to Workspace:Raycast().",
    },
    "FindPartOnRayWithIgnoreList": {
        "ruleId": "RBXAPI007", "api": "FindPartOnRayWithIgnoreList()",
        "replacement": "Workspace:Raycast() with RaycastParams",
        "message": "The legacy ray query is deprecated; migrate to Workspace:Raycast().",
    },
    "FindPartOnRayWithWhitelist": {
        "ruleId": "RBXAPI007", "api": "FindPartOnRayWithWhitelist()",
        "replacement": "Workspace:Raycast() with RaycastParams",
        "message": "The legacy ray query is deprecated; migrate to Workspace:Raycast().",
    },
    "FindPartOnRayWithWhiteList": {
        "ruleId": "RBXAPI007", "api": "FindPartOnRayWithWhiteList()",
        "replacement": "Workspace:Raycast() with RaycastParams",
        "message": "The legacy ray query is deprecated; migrate to Workspace:Raycast().",
    },
    "FindPartsInRegion3": {
        "ruleId": "RBXAPI008", "api": "FindPartsInRegion3()",
        "replacement": "GetPartBoundsInBox() or GetPartBoundsInRadius() with OverlapParams",
        "message": "Region3 part queries are deprecated; use the spatial-query APIs and OverlapParams.",
    },
    "FindPartsInRegion3WithIgnoreList": {
        "ruleId": "RBXAPI008", "api": "FindPartsInRegion3WithIgnoreList()",
        "replacement": "GetPartBoundsInBox() or GetPartBoundsInRadius() with OverlapParams",
        "message": "Region3 part queries are deprecated; use the spatial-query APIs and OverlapParams.",
    },
    "FindPartsInRegion3WithWhitelist": {
        "ruleId": "RBXAPI008", "api": "FindPartsInRegion3WithWhitelist()",
        "replacement": "GetPartBoundsInBox() or GetPartBoundsInRadius() with OverlapParams",
        "message": "Region3 part queries are deprecated; use the spatial-query APIs and OverlapParams.",
    },
    "FindPartsInRegion3WithWhiteList": {
        "ruleId": "RBXAPI008", "api": "FindPartsInRegion3WithWhiteList()",
        "replacement": "GetPartBoundsInBox() or GetPartBoundsInRadius() with OverlapParams",
        "message": "Region3 part queries are deprecated; use the spatial-query APIs and OverlapParams.",
    },
}

_FILTER_RULES = {
    "Blacklist": {
        "ruleId": "RBXAPI009", "api": "Enum.RaycastFilterType.Blacklist",
        "replacement": "Enum.RaycastFilterType.Exclude",
        "message": "Blacklist is a deprecated RaycastFilterType name; use Exclude.",
    },
    "Whitelist": {
        "ruleId": "RBXAPI010", "api": "Enum.RaycastFilterType.Whitelist",
        "replacement": "Enum.RaycastFilterType.Include",
        "message": "Whitelist is a deprecated RaycastFilterType name; use Include.",
    },
}

_BODY_MOVER_RULES = {
    "BodyVelocity": {
        "ruleId": "RBXAPI011", "replacement": "LinearVelocity",
        "message": "BodyVelocity is a legacy BodyMover; migrate to LinearVelocity and attachments.",
    },
    "BodyAngularVelocity": {
        "ruleId": "RBXAPI012", "replacement": "AngularVelocity",
        "message": "BodyAngularVelocity is a legacy BodyMover; migrate to AngularVelocity and attachments.",
    },
    "BodyForce": {
        "ruleId": "RBXAPI013", "replacement": "VectorForce",
        "message": "BodyForce is a legacy BodyMover; migrate to VectorForce and attachments.",
    },
    "BodyGyro": {
        "ruleId": "RBXAPI014", "replacement": "AlignOrientation",
        "message": "BodyGyro is a legacy BodyMover; migrate to AlignOrientation and attachments.",
    },
    "BodyPosition": {
        "ruleId": "RBXAPI015", "replacement": "AlignPosition",
        "message": "BodyPosition is a legacy BodyMover; migrate to AlignPosition and attachments.",
    },
    "BodyThrust": {
        "ruleId": "RBXAPI016", "replacement": "VectorForce",
        "message": "BodyThrust is a legacy BodyMover; migrate to VectorForce and attachments.",
    },
    "RocketPropulsion": {
        "ruleId": "RBXAPI017", "replacement": "constraint-based motion",
        "message": "RocketPropulsion is a legacy BodyMover; replace it with an explicit constraint-based design.",
    },
}


class _TimeBudgetExceeded(Exception):
    pass


def _long_bracket_opener(text: str, offset: int) -> tuple[int, str] | None:
    if offset >= len(text) or text[offset] != "[":
        return None
    cursor = offset + 1
    while cursor < len(text) and text[cursor] == "=":
        cursor += 1
    if cursor < len(text) and text[cursor] == "[":
        equals = text[offset + 1:cursor]
        return cursor + 1, "]" + equals + "]"
    return None


def _lex_line(line: str, line_number: int, state: dict[str, str | None], deadline: float):
    """Yield code identifiers, symbols and string literals, excluding comments."""
    cursor = 0
    for state_key in ("commentEnd", "stringEnd"):
        end_marker = state[state_key]
        if end_marker is not None:
            end_index = line.find(end_marker)
            if end_index < 0:
                return
            cursor = end_index + len(end_marker)
            state[state_key] = None

    while cursor < len(line):
        if cursor % 4096 == 0 and time.monotonic() >= deadline:
            raise _TimeBudgetExceeded
        char = line[cursor]
        if char.isspace():
            cursor += 1
            continue
        if line.startswith("--", cursor):
            opener = _long_bracket_opener(line, cursor + 2)
            if opener is None:
                return
            content_start, end_marker = opener
            end_index = line.find(end_marker, content_start)
            if end_index < 0:
                state["commentEnd"] = end_marker
                return
            cursor = end_index + len(end_marker)
            continue
        if char in ("'", '"'):
            quote = char
            start = cursor
            value_start = cursor + 1
            cursor += 1
            escaped = False
            while cursor < len(line):
                if cursor % 4096 == 0 and time.monotonic() >= deadline:
                    raise _TimeBudgetExceeded
                current = line[cursor]
                if escaped:
                    escaped = False
                elif current == "\\":
                    escaped = True
                elif current == quote:
                    yield "string", line[value_start:cursor], line_number, start + 1
                    cursor += 1
                    break
                cursor += 1
            continue
        long_string = _long_bracket_opener(line, cursor)
        if long_string is not None:
            content_start, end_marker = long_string
            start = cursor
            end_index = line.find(end_marker, content_start)
            if end_index < 0:
                state["stringEnd"] = end_marker
                return
            yield "string", line[content_start:end_index], line_number, start + 1
            cursor = end_index + len(end_marker)
            continue
        if char.isalpha() or char == "_":
            start = cursor
            cursor += 1
            while cursor < len(line) and (line[cursor].isalnum() or line[cursor] == "_"):
                if cursor % 4096 == 0 and time.monotonic() >= deadline:
                    raise _TimeBudgetExceeded
                cursor += 1
            yield "identifier", line[start:cursor], line_number, start + 1
            continue
        if char in ".:()":
            yield "symbol", char, line_number, cursor + 1
        cursor += 1


def _make_finding(path: str, token: tuple[str, str, int, int], rule: dict[str, str], api: str | None = None):
    api_name = api or rule["api"]
    return {
        "path": path,
        "line": token[2],
        "column": token[3],
        "ruleId": rule["ruleId"],
        "api": api_name,
        "severity": "warning",
        "message": rule["message"],
        "replacement": rule["replacement"],
    }


def _line_findings(line: str, path: str, line_number: int,
                   state: dict[str, str | None], deadline: float):
    history = deque(maxlen=5)
    for token in _lex_line(line, line_number, state, deadline):
        if token[0] == "string" and token[1] in _BODY_MOVER_RULES:
            if (len(history) >= 4 and
                    [(item[0], item[1]) for item in list(history)[-4:]] == [
                        ("identifier", "Instance"), ("symbol", "."),
                        ("identifier", "new"), ("symbol", "("),
                    ]):
                rule = _BODY_MOVER_RULES[token[1]]
                yield _make_finding(path, token, rule, f"Instance.new({token[1]!r})")

        if token[0] == "identifier" and token[1] in _FILTER_RULES:
            if (len(history) >= 4 and
                    [(item[0], item[1]) for item in list(history)[-4:]] == [
                        ("identifier", "Enum"), ("symbol", "."),
                        ("identifier", "RaycastFilterType"), ("symbol", "."),
                    ]):
                yield _make_finding(path, token, _FILTER_RULES[token[1]])

        if token[1] == "(" and history:
            call = history[-1]
            before_call = history[-2] if len(history) >= 2 else None
            if call[0] == "identifier" and call[1] in _GLOBAL_CALL_RULES:
                if before_call is None or before_call[1] not in (".", ":", "function"):
                    yield _make_finding(path, call, _GLOBAL_CALL_RULES[call[1]])
            elif (call[0] == "identifier" and call[1] in _METHOD_RULES and
                  before_call is not None and before_call[1] in (".", ":")):
                yield _make_finding(path, call, _METHOD_RULES[call[1]])
        history.append(token)


def audit_luau_api_compatibility(root: Path, *, file_limit: int = DEFAULT_FILE_LIMIT,
                                 cursor: int = 0, limit: int = 100,
                                 time_budget_seconds: float = 20.0) -> dict[str, Any]:
    """Find selected legacy Roblox API patterns without returning source text."""
    if isinstance(file_limit, bool) or not isinstance(file_limit, int) or not 1 <= file_limit <= MAX_FILES:
        raise ValueError("maxFiles must be an integer between 1 and 1000")
    if isinstance(cursor, bool) or not isinstance(cursor, int) or not 0 <= cursor <= MAX_CURSOR:
        raise ValueError("cursor must be an integer between 0 and 100000")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_PAGE_SIZE:
        raise ValueError("limit must be an integer between 1 and 200")
    if isinstance(time_budget_seconds, bool) or not isinstance(time_budget_seconds, (int, float)):
        raise ValueError("timeBudgetSeconds must be a finite number between 1 and 30")
    try:
        time_budget_seconds = float(time_budget_seconds)
    except (OverflowError, ValueError) as exc:
        raise ValueError("timeBudgetSeconds must be a finite number between 1 and 30") from exc
    if not math.isfinite(time_budget_seconds) or not 1 <= time_budget_seconds <= MAX_TIME_BUDGET_SECONDS:
        raise ValueError("timeBudgetSeconds must be a finite number between 1 and 30")

    root = Path(root).resolve()
    if not root.is_dir():
        raise ValueError("localDir must be an existing directory")
    started = time.monotonic()
    deadline = started + time_budget_seconds
    discovery = discover_luau_files(root, file_limit=file_limit, deadline=deadline)
    findings: list[dict[str, Any]] = []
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

        relative_path = path.relative_to(root).as_posix()
        lexical_state: dict[str, str | None] = {"commentEnd": None, "stringEnd": None}
        try:
            for line_number, line in enumerate(source.splitlines(), start=1):
                if time.monotonic() >= deadline:
                    raise _TimeBudgetExceeded
                for finding in _line_findings(line, relative_path, line_number,
                                              lexical_state, deadline):
                    if len(findings) >= MAX_FINDINGS:
                        truncated_reason = truncated_reason or "finding_limit"
                        break
                    findings.append(finding)
                if truncated_reason == "finding_limit":
                    break
        except _TimeBudgetExceeded:
            truncated_reason = truncated_reason or "time_budget"
        if truncated_reason in ("time_budget", "finding_limit"):
            break

    findings.sort(key=lambda row: (row["path"], row["line"], row["column"], row["ruleId"]))
    total_findings = len(findings)
    page = findings[cursor:cursor + limit]
    next_cursor = cursor + len(page)
    rule_counts: dict[str, int] = {}
    for finding in findings:
        rule_counts[finding["ruleId"]] = rule_counts.get(finding["ruleId"], 0) + 1

    all_files_scanned = files_scanned == len(discovery["files"]) and not unreadable_files and not oversize_files
    complete = (truncated_reason is None and all_files_scanned and
                discovery["unreadableDirectories"] == 0 and discovery["skippedSymlinks"] == 0)
    return {
        "ok": True,
        "ruleset": "arena-roblox-api-compatibility/1",
        "coverage": {
            "filesSelected": len(discovery["files"]),
            "filesScanned": files_scanned,
            "sourceBytes": source_bytes,
            "maxSourceBytes": MAX_SOURCE_BYTES,
            "oversizeFiles": oversize_files,
            "unreadableFiles": unreadable_files,
            "unreadableDirectories": discovery["unreadableDirectories"],
            "skippedSymlinks": discovery["skippedSymlinks"],
            "directoryEntriesVisited": discovery["entriesSeen"],
            "complete": complete,
            "truncatedReason": truncated_reason,
        },
        "summary": {
            "totalFindings": total_findings,
            "ruleCounts": dict(sorted(rule_counts.items())),
            "returned": len(page),
            "cursor": cursor,
            "nextCursor": next_cursor if next_cursor < total_findings else None,
        },
        "findings": page,
        "limits": [
            f"Discovery is capped at {MAX_FILES} files, {MAX_DISCOVERY_DIRECTORIES} directories and {MAX_DISCOVERY_ENTRIES} directory entries; source at {MAX_SOURCE_BYTES} bytes total and {MAX_SINGLE_SOURCE_BYTES} bytes per file.",
            f"Findings are capped at {MAX_FINDINGS}; analysis stops after {MAX_TIME_BUDGET_SECONDS} seconds; each page has at most {MAX_PAGE_SIZE} findings.",
            "This curated migration set is not a complete Roblox API database and does not replace current engine documentation.",
            "Comments are ignored; only simple same-line API call and Instance.new string patterns are recognized.",
            "Shadowed names, computed calls, multiline expressions, and dynamic class names can cause false positives or be missed.",
            "No source text, absolute path, or file contents are returned; use luau_check and Studio tests for separate evidence.",
        ],
    }
