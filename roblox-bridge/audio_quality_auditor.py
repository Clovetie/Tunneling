"""Bounded, read-only PCM WAV quality metrics for local audio asset folders."""
from __future__ import annotations

import math
import os
import stat
import time
import wave
from pathlib import Path
from typing import Any

MAX_FILES = 500
DEFAULT_FILE_LIMIT = 100
MAX_DIRECTORY_ENTRIES = 20_000
MAX_DIRECTORIES = 5_000
MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_TOTAL_BYTES = 64 * 1024 * 1024
MAX_SAMPLES = 5_000_000
MAX_PAGE_SIZE = 200
MAX_CURSOR = 100_000
MAX_TIME_BUDGET_SECONDS = 30
CHUNK_FRAMES = 4_096
SKIP_DIRECTORIES = frozenset((
    ".git", ".hg", ".svn", ".venv", "venv", "node_modules", "__pycache__",
    ".ruff_cache", ".pytest_cache", ".mypy_cache", "build", "dist", "target",
    "coverage", ".next", ".turbo",
))


class _TimeBudgetExceeded(Exception):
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


def _discover_wavs(root: Path, file_limit: int, deadline: float) -> dict[str, Any]:
    files: list[Path] = []
    pending = [root]
    entries_seen = 0
    directories_seen = 0
    skipped_symlinks = 0
    unreadable_directories = 0
    truncated_reason = None

    while pending:
        if time.monotonic() >= deadline:
            truncated_reason = truncated_reason or "time_budget"
            break
        current = pending.pop()
        directories_seen += 1
        if directories_seen > MAX_DIRECTORIES:
            truncated_reason = truncated_reason or "directory_limit"
            break
        try:
            collected: list[tuple[str, str, Path]] = []
            with os.scandir(current) as iterator:
                for entry in iterator:
                    if time.monotonic() >= deadline:
                        truncated_reason = truncated_reason or "time_budget"
                        break
                    if entries_seen >= MAX_DIRECTORY_ENTRIES:
                        truncated_reason = truncated_reason or "entry_limit"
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
                              Path(entry.name).suffix.lower() == ".wav"):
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
                if directories_seen + len(child_directories) >= MAX_DIRECTORIES:
                    truncated_reason = truncated_reason or "directory_limit"
                    break
                child_directories.append(path)
            else:
                if len(files) >= file_limit:
                    truncated_reason = truncated_reason or "file_limit"
                    break
                files.append(path)

        if truncated_reason in ("time_budget", "entry_limit", "file_limit", "directory_limit"):
            break
        pending.extend(reversed(child_directories))

    return {
        "files": files,
        "entriesSeen": entries_seen,
        "directoriesSeen": directories_seen,
        "skippedSymlinks": skipped_symlinks,
        "unreadableDirectories": unreadable_directories,
        "truncatedReason": truncated_reason,
    }


def _dbfs(amplitude: float, full_scale: int) -> float | None:
    if amplitude <= 0:
        return None
    return round(20.0 * math.log10(amplitude / full_scale), 3)


def _sample_value(raw: bytes, offset: int, width: int) -> int:
    if width == 1:
        return raw[offset] - 128
    return int.from_bytes(raw[offset:offset + width], "little", signed=True)


def _finding(code: str, message: str, severity: str = "review") -> dict[str, str]:
    return {"code": code, "severity": severity, "message": message}


def _analyze_wave(reader: wave.Wave_read, *, silence_threshold_dbfs: float,
                  max_edge_silence_ms: float, max_dc_offset: float, deadline: float,
                  sample_budget: int) -> tuple[dict[str, Any], list[dict[str, str]], int, str | None]:
    if reader.getcomptype() != "NONE":
        return {"status": "unsupported", "reason": "compressed_wave"}, [
            _finding("UNSUPPORTED_WAVE", "Only uncompressed PCM WAV data is measured.", "info")
        ], 0, None

    channels = reader.getnchannels()
    sample_width = reader.getsampwidth()
    sample_rate = reader.getframerate()
    declared_frames = reader.getnframes()
    if channels < 1 or channels > 8 or sample_width not in (1, 2, 3, 4) or sample_rate <= 0 or declared_frames < 0:
        return {"status": "unsupported", "reason": "unsupported_wave_format"}, [
            _finding("UNSUPPORTED_WAVE", "WAV channel count, sample width or sample rate is outside the supported PCM range.", "info")
        ], 0, None

    full_scale = 1 << (sample_width * 8 - 1)
    frame_width = channels * sample_width
    silence_amplitude = 10 ** (silence_threshold_dbfs / 20.0)
    frames_read = 0
    sample_count = 0
    peak = 0
    sum_squares = 0
    channel_sums = [0] * channels
    clipped_samples = 0
    leading_silence_frames = 0
    trailing_silence_frames = 0
    signal_seen = False
    partial_reason = None

    while frames_read < declared_frames:
        if time.monotonic() >= deadline:
            partial_reason = "time_budget"
            break
        frames_allowed = sample_budget // channels
        if frames_allowed <= 0:
            partial_reason = "sample_limit"
            break
        requested_frames = min(CHUNK_FRAMES, declared_frames - frames_read, frames_allowed)
        try:
            raw = reader.readframes(requested_frames)
        except (EOFError, OSError, wave.Error):
            partial_reason = "invalid_wave_data"
            break
        if not raw:
            partial_reason = "truncated_wave_data"
            break
        usable_length = len(raw) - (len(raw) % frame_width)
        if usable_length != len(raw):
            partial_reason = "truncated_wave_data"
        frame_count = usable_length // frame_width
        if frame_count == 0:
            break

        for frame_index in range(frame_count):
            frame_start = frame_index * frame_width
            frame_silent = True
            for channel in range(channels):
                value = _sample_value(raw, frame_start + channel * sample_width, sample_width)
                magnitude = abs(value)
                if magnitude > peak:
                    peak = magnitude
                sum_squares += value * value
                channel_sums[channel] += value
                sample_count += 1
                if magnitude >= full_scale - 1:
                    clipped_samples += 1
                if magnitude / full_scale > silence_amplitude:
                    frame_silent = False
            if not signal_seen:
                if frame_silent:
                    leading_silence_frames += 1
                else:
                    signal_seen = True
            if frame_silent:
                trailing_silence_frames += 1
            else:
                trailing_silence_frames = 0

        frames_read += frame_count
        sample_budget -= frame_count * channels
        if partial_reason == "truncated_wave_data":
            break

    if not signal_seen:
        trailing_silence_frames = frames_read
    duration_seconds = frames_read / sample_rate
    peak_dbfs = _dbfs(peak, full_scale)
    rms = math.sqrt(sum_squares / sample_count) if sample_count else 0.0
    rms_dbfs = _dbfs(rms, full_scale)
    dc_by_channel = [round(total / max(1, frames_read) / full_scale, 6) for total in channel_sums]
    max_abs_dc = max((abs(value) for value in dc_by_channel), default=0.0)
    leading_ms = 1000.0 * leading_silence_frames / sample_rate
    trailing_ms = 1000.0 * trailing_silence_frames / sample_rate
    clipped_percent = 100.0 * clipped_samples / sample_count if sample_count else 0.0

    metrics = {
        "status": "partial" if partial_reason else "analyzed",
        "sampleRate": sample_rate,
        "channels": channels,
        "sampleWidthBits": sample_width * 8,
        "declaredFrames": declared_frames,
        "framesAnalyzed": frames_read,
        "durationSeconds": round(duration_seconds, 6),
        "peakDbFS": peak_dbfs,
        "rmsDbFS": rms_dbfs,
        "clippedSamples": clipped_samples,
        "clippedPercent": round(clipped_percent, 6),
        "dcOffsetByChannel": dc_by_channel,
        "maxAbsDcOffset": round(max_abs_dc, 6),
        "leadingSilenceMs": round(leading_ms, 3),
        "trailingSilenceMs": round(trailing_ms, 3),
    }
    findings = []
    if clipped_samples:
        findings.append(_finding(
            "DIGITAL_CLIPPING",
            f"{clipped_samples} samples reached the PCM rails ({clipped_percent:.4f}% of analyzed samples).",
        ))
    if max_abs_dc > max_dc_offset:
        findings.append(_finding(
            "HIGH_DC_OFFSET",
            f"At least one channel has a normalized DC offset of {max_abs_dc:.4f}, above the configured threshold.",
        ))
    if leading_ms > max_edge_silence_ms or trailing_ms > max_edge_silence_ms:
        findings.append(_finding(
            "EDGE_SILENCE",
            f"Leading/trailing silence is {leading_ms:.1f}/{trailing_ms:.1f} ms; review the configured edge-silence limit.",
            "info",
        ))
    if peak_dbfs is None or peak_dbfs <= silence_threshold_dbfs:
        findings.append(_finding(
            "NEAR_SILENT",
            "No meaningful signal exceeded the configured silence threshold.",
            "warning",
        ))
    return metrics, findings, sample_count, partial_reason


def audit_wav_quality(root: Path, *, file_limit: int = DEFAULT_FILE_LIMIT, cursor: int = 0,
                      limit: int = 100, time_budget_seconds: float = 20.0,
                      silence_threshold_dbfs: float = -50.0,
                      max_edge_silence_ms: float = 250.0,
                      max_dc_offset: float = 0.05) -> dict[str, Any]:
    """Measure bounded PCM WAV metrics; never returns audio bytes or absolute paths."""
    if isinstance(file_limit, bool) or not isinstance(file_limit, int) or not 1 <= file_limit <= MAX_FILES:
        raise ValueError("maxFiles must be an integer between 1 and 500")
    if isinstance(cursor, bool) or not isinstance(cursor, int) or not 0 <= cursor <= MAX_CURSOR:
        raise ValueError("cursor must be an integer between 0 and 100000")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_PAGE_SIZE:
        raise ValueError("limit must be an integer between 1 and 200")
    time_budget_seconds = _finite_number(
        time_budget_seconds, "timeBudgetSeconds", 1, MAX_TIME_BUDGET_SECONDS)
    silence_threshold_dbfs = _finite_number(silence_threshold_dbfs, "silenceThresholdDbFS", -100, -10)
    max_edge_silence_ms = _finite_number(max_edge_silence_ms, "maxEdgeSilenceMs", 0, 10_000)
    max_dc_offset = _finite_number(max_dc_offset, "maxDcOffset", 0, 1)

    root = Path(root).resolve()
    if not root.is_dir():
        raise ValueError("localDir must be an existing directory")
    started = time.monotonic()
    deadline = started + time_budget_seconds
    discovery = _discover_wavs(root, file_limit, deadline)
    rows: list[dict[str, Any]] = []
    total_bytes = 0
    samples_remaining = MAX_SAMPLES
    files_analyzed = 0
    oversize_files = 0
    unreadable_files = 0
    unsupported_files = 0
    findings_count: dict[str, int] = {}
    truncated_reason = discovery["truncatedReason"]

    for path in discovery["files"]:
        relative = path.relative_to(root).as_posix()
        if time.monotonic() >= deadline:
            truncated_reason = truncated_reason or "time_budget"
            break
        descriptor = None
        row: dict[str, Any] = {"path": relative, "status": "skipped", "findings": []}
        try:
            descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(descriptor, "rb") as file_obj:
                descriptor = None
                metadata = os.fstat(file_obj.fileno())
                if not stat.S_ISREG(metadata.st_mode):
                    unreadable_files += 1
                    row["reason"] = "not_regular_file"
                    row["findings"] = [_finding("UNREADABLE_WAV", "WAV path did not resolve to a regular file.", "info")]
                elif metadata.st_size > MAX_FILE_BYTES:
                    oversize_files += 1
                    truncated_reason = truncated_reason or "file_size_limit"
                    row["reason"] = "file_size_limit"
                    row["findings"] = [_finding("FILE_TOO_LARGE", "WAV exceeds the per-file analysis limit.", "info")]
                elif total_bytes + metadata.st_size > MAX_TOTAL_BYTES:
                    row["reason"] = "total_byte_budget"
                    row["findings"] = [_finding("TOTAL_BUDGET", "Further files exceed the total byte-analysis budget.", "info")]
                    truncated_reason = truncated_reason or "total_byte_budget"
                else:
                    total_bytes += metadata.st_size
                    try:
                        with wave.open(file_obj, "rb") as reader:
                            metrics, file_findings, samples_read, partial_reason = _analyze_wave(
                                reader,
                                silence_threshold_dbfs=silence_threshold_dbfs,
                                max_edge_silence_ms=max_edge_silence_ms,
                                max_dc_offset=max_dc_offset, deadline=deadline,
                                sample_budget=samples_remaining,
                            )
                    except (wave.Error, EOFError, OSError, ValueError):
                        metrics = {"status": "invalid", "reason": "malformed_or_unsupported_wave"}
                        file_findings = [_finding(
                            "INVALID_WAVE", "The file is not a readable uncompressed PCM WAV.", "warning")]
                        samples_read = 0
                        partial_reason = None
                    row["status"] = metrics["status"]
                    row["metrics"] = metrics
                    row["findings"] = file_findings
                    if metrics["status"] in ("analyzed", "partial"):
                        files_analyzed += 1
                        samples_remaining -= samples_read
                    elif metrics["status"] == "unsupported":
                        unsupported_files += 1
                        row["reason"] = metrics.get("reason", "unsupported_wave_format")
                    elif metrics["status"] == "invalid":
                        unreadable_files += 1
                        row["reason"] = metrics.get("reason", "invalid_wave")
                    if partial_reason:
                        truncated_reason = truncated_reason or partial_reason
        except OSError:
            unreadable_files += 1
            row["reason"] = "unreadable_file"
            row["findings"] = [_finding("UNREADABLE_WAV", "WAV file could not be safely opened.", "info")]
        finally:
            if descriptor is not None:
                os.close(descriptor)
        rows.append(row)
        if truncated_reason in ("time_budget", "sample_limit", "invalid_wave_data", "truncated_wave_data", "total_byte_budget"):
            break

    for row in rows:
        for finding in row.get("findings", []):
            code = finding["code"]
            findings_count[code] = findings_count.get(code, 0) + 1
    rows.sort(key=lambda row: row["path"])
    total_rows = len(rows)
    page = rows[cursor:cursor + limit]
    next_cursor = cursor + len(page)
    complete = (truncated_reason is None and len(rows) == len(discovery["files"]) and
                oversize_files == 0 and unreadable_files == 0 and unsupported_files == 0 and
                discovery["unreadableDirectories"] == 0 and discovery["skippedSymlinks"] == 0)
    return {
        "ok": True,
        "coverage": {
            "filesSelected": len(discovery["files"]),
            "filesReported": len(rows),
            "filesAnalyzed": files_analyzed,
            "bytesAnalyzed": total_bytes,
            "maxTotalBytes": MAX_TOTAL_BYTES,
            "maxFileBytes": MAX_FILE_BYTES,
            "samplesAnalyzed": MAX_SAMPLES - samples_remaining,
            "maxSamples": MAX_SAMPLES,
            "oversizeFiles": oversize_files,
            "unreadableFiles": unreadable_files,
            "unsupportedFiles": unsupported_files,
            "unreadableDirectories": discovery["unreadableDirectories"],
            "skippedSymlinks": discovery["skippedSymlinks"],
            "directoryEntriesVisited": discovery["entriesSeen"],
            "complete": complete,
            "truncatedReason": truncated_reason,
        },
        "summary": {
            "totalFiles": total_rows,
            "totalFindings": sum(findings_count.values()),
            "findingsByCode": dict(sorted(findings_count.items())),
            "returned": len(page),
            "cursor": cursor,
            "nextCursor": next_cursor if next_cursor < total_rows else None,
        },
        "files": page,
        "thresholds": {
            "silenceThresholdDbFS": silence_threshold_dbfs,
            "maxEdgeSilenceMs": max_edge_silence_ms,
            "maxDcOffset": max_dc_offset,
        },
        "limits": [
            f"Scans at most {MAX_FILES} files, {MAX_DIRECTORY_ENTRIES} directory entries and {MAX_DIRECTORIES} directories.",
            f"Reads at most {MAX_FILE_BYTES} bytes per file and {MAX_TOTAL_BYTES} bytes / {MAX_SAMPLES} samples per audit, within 30 seconds.",
            "Only uncompressed integer PCM WAV (8/16/24/32-bit, up to 8 channels) is measured; compressed audio is reported as unsupported.",
            "Metrics are signal heuristics, not listening tests, Roblox upload validation or loudness compliance certification.",
            "Audio bytes and absolute paths are never returned; paths are relative to localDir.",
        ],
    }
