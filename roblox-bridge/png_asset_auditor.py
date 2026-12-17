"""Bounded, read-only structural and dimension audit for local PNG assets."""
from __future__ import annotations

import math
import os
import stat
import struct
import time
import zlib
from pathlib import Path
from typing import Any

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
MAX_FILES = 500
DEFAULT_FILE_LIMIT = 100
MAX_DIRECTORY_ENTRIES = 20_000
MAX_DIRECTORIES = 5_000
MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_TOTAL_BYTES = 64 * 1024 * 1024
MAX_PIXELS_PER_FILE = 16_777_216
MAX_TOTAL_PIXELS = 64_000_000
MAX_DECOMPRESSED_BYTES = 64 * 1024 * 1024
MAX_TOTAL_DECOMPRESSED_BYTES = 128 * 1024 * 1024
MAX_CHUNKS_PER_FILE = 20_000
MAX_PAGE_SIZE = 200
MAX_CURSOR = 100_000
MAX_TIME_BUDGET_SECONDS = 30
_DECOMPRESS_CHUNK = 64 * 1024
_SKIP_DIRECTORIES = frozenset((
    ".git", ".hg", ".svn", ".venv", "venv", "node_modules", "__pycache__",
    ".ruff_cache", ".pytest_cache", ".mypy_cache", "build", "dist", "target",
    "coverage", ".next", ".turbo",
))
_COLOR_TYPES = {
    0: ("grayscale", 1),
    2: ("truecolor", 3),
    3: ("indexed", 1),
    4: ("grayscale_alpha", 2),
    6: ("truecolor_alpha", 4),
}
_VALID_DEPTHS = {
    0: frozenset((1, 2, 4, 8, 16)),
    2: frozenset((8, 16)),
    3: frozenset((1, 2, 4, 8)),
    4: frozenset((8, 16)),
    6: frozenset((8, 16)),
}
_CRITICAL_CHUNKS = frozenset((b"IHDR", b"PLTE", b"IDAT", b"IEND"))
_UNSUPPORTED_CHUNKS = frozenset((b"acTL", b"fcTL", b"fdAT"))


class _PngError(ValueError):
    """Malformed or corrupted PNG container/data."""


class _UnsupportedPng(ValueError):
    """PNG feature intentionally outside the bounded inspector's scope."""


class _TimeBudgetExceeded(Exception):
    pass


class _AuditBudgetExceeded(Exception):
    pass


class _OversizePng(ValueError):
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


def _discover_pngs(root: Path, file_limit: int, deadline: float) -> dict[str, Any]:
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
                            if entry.name in _SKIP_DIRECTORIES:
                                continue
                            collected.append((entry.name, "directory", Path(entry.path)))
                        elif (entry.is_file(follow_symlinks=False) and
                              Path(entry.name).suffix.lower() == ".png"):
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


def _parse_header(data: bytes, deadline: float) -> tuple[dict[str, Any], list[memoryview], int, int]:
    if len(data) < len(PNG_SIGNATURE) or data[:8] != PNG_SIGNATURE:
        raise _PngError("invalid_signature")

    view = memoryview(data)
    offset = len(PNG_SIGNATURE)
    chunk_count = 0
    ihdr = None
    palette_length = 0
    transparency_length = None
    idat_parts: list[memoryview] = []
    compressed_bytes = 0
    seen_idat = False
    idat_ended = False
    seen_palette = False
    seen_transparency = False
    seen_iend = False

    while offset < len(view):
        if time.monotonic() >= deadline:
            raise _TimeBudgetExceeded
        if offset + 12 > len(view):
            raise _PngError("truncated_chunk_header")
        chunk_count += 1
        if chunk_count > MAX_CHUNKS_PER_FILE:
            raise _UnsupportedPng("chunk_limit")
        length = struct.unpack_from(">I", view, offset)[0]
        chunk_type = bytes(view[offset + 4:offset + 8])
        if not all(65 <= byte <= 90 or 97 <= byte <= 122 for byte in chunk_type):
            raise _PngError("invalid_chunk_type")
        if not (65 <= chunk_type[2] <= 90):
            raise _PngError("invalid_reserved_chunk_bit")
        data_start = offset + 8
        data_end = data_start + length
        crc_end = data_end + 4
        if crc_end > len(view):
            raise _PngError("truncated_chunk_data")
        chunk_data = view[data_start:data_end]
        expected_crc = struct.unpack_from(">I", view, data_end)[0]
        actual_crc = zlib.crc32(chunk_type)
        actual_crc = zlib.crc32(chunk_data, actual_crc) & 0xFFFFFFFF
        if actual_crc != expected_crc:
            raise _PngError("invalid_chunk_crc")

        if chunk_count == 1 and chunk_type != b"IHDR":
            raise _PngError("ihdr_not_first")
        if chunk_type == b"IHDR":
            if ihdr is not None or length != 13:
                raise _PngError("invalid_ihdr")
            width, height, bit_depth, color_type, compression, filter_method, interlace = struct.unpack(
                ">IIBBBBB", chunk_data)
            if width == 0 or height == 0:
                raise _PngError("zero_dimensions")
            if color_type not in _COLOR_TYPES or bit_depth not in _VALID_DEPTHS[color_type]:
                raise _UnsupportedPng("unsupported_bit_depth_or_color_type")
            if compression != 0 or filter_method != 0 or interlace not in (0, 1):
                raise _PngError("invalid_ihdr_method")
            pixels = width * height
            color_name, channels = _COLOR_TYPES[color_type]
            row_bytes = (width * channels * bit_depth + 7) // 8
            ihdr = {
                "width": width,
                "height": height,
                "bitDepth": bit_depth,
                "colorType": color_name,
                "channels": channels,
                "pixels": pixels,
                "rowBytes": row_bytes,
                "interlace": interlace,
            }
        elif ihdr is None:
            raise _PngError("ihdr_not_first")
        elif chunk_type == b"PLTE":
            if (seen_palette or seen_transparency or seen_idat or
                    ihdr["colorType"] in ("grayscale", "grayscale_alpha")):
                raise _PngError("invalid_palette_order")
            if length == 0 or length > 768 or length % 3:
                raise _PngError("invalid_palette")
            palette_length = length // 3
            if ihdr["colorType"] == "indexed" and palette_length > 1 << ihdr["bitDepth"]:
                raise _PngError("palette_exceeds_bit_depth")
            seen_palette = True
        elif chunk_type == b"tRNS":
            if seen_transparency or seen_idat:
                raise _PngError("invalid_transparency_order")
            if ihdr["colorType"] in ("truecolor_alpha", "grayscale_alpha"):
                raise _PngError("transparency_conflicts_with_alpha")
            if ihdr["colorType"] == "grayscale" and length != 2:
                raise _PngError("invalid_grayscale_transparency")
            if ihdr["colorType"] == "truecolor" and length != 6:
                raise _PngError("invalid_truecolor_transparency")
            if ihdr["colorType"] == "indexed" and (not seen_palette or not 1 <= length <= palette_length):
                raise _PngError("invalid_indexed_transparency")
            transparency_length = length
            seen_transparency = True
        elif chunk_type == b"IDAT":
            if idat_ended:
                raise _PngError("nonconsecutive_idat")
            seen_idat = True
            compressed_bytes += length
            idat_parts.append(chunk_data)
        elif chunk_type == b"IEND":
            if length != 0 or not seen_idat:
                raise _PngError("invalid_iend")
            seen_iend = True
            offset = crc_end
            if offset != len(view):
                raise _PngError("data_after_iend")
            break
        else:
            if chunk_type in _UNSUPPORTED_CHUNKS:
                raise _UnsupportedPng("animated_png")
            if seen_idat:
                idat_ended = True
            if chunk_type not in _CRITICAL_CHUNKS and not (chunk_type[0] & 0x20):
                raise _UnsupportedPng("unknown_critical_chunk")
        if chunk_type not in (b"IDAT", b"IHDR", b"PLTE", b"tRNS", b"IEND") and seen_idat:
            idat_ended = True
        offset = crc_end

    if ihdr is None or not seen_iend or not seen_idat:
        raise _PngError("missing_required_chunk")
    if ihdr["colorType"] == "indexed" and not seen_palette:
        raise _PngError("indexed_png_missing_palette")
    if compressed_bytes == 0:
        raise _PngError("empty_idat")
    ihdr["hasTransparency"] = (ihdr["colorType"] in ("truecolor_alpha", "grayscale_alpha") or
                               transparency_length is not None)
    ihdr["compressedBytes"] = compressed_bytes
    if ihdr["interlace"] == 1:
        raise _UnsupportedPng("interlaced_png")
    return ihdr, idat_parts, chunk_count


def _validate_scanline_stream(ihdr: dict[str, Any], idat_parts: list[memoryview],
                              deadline: float, decompressed_limit: int) -> tuple[int, list[int]]:
    row_bytes = ihdr["rowBytes"]
    row_stride = row_bytes + 1
    expected_bytes = row_stride * ihdr["height"]
    if expected_bytes > MAX_DECOMPRESSED_BYTES:
        raise _OversizePng("decompressed_byte_limit")
    if expected_bytes > decompressed_limit:
        raise _AuditBudgetExceeded("decompressed_byte_budget")

    decompressor = zlib.decompressobj()
    output_bytes = 0
    filter_types: set[int] = set()

    def consume(output: bytes) -> None:
        nonlocal output_bytes
        if not output:
            return
        if output_bytes + len(output) > expected_bytes:
            raise _PngError("decompressed_data_exceeds_dimensions")
        first_row = (row_stride - output_bytes % row_stride) % row_stride
        for position in range(first_row, len(output), row_stride):
            filter_type = output[position]
            if filter_type > 4:
                raise _PngError("invalid_scanline_filter")
            filter_types.add(filter_type)
        output_bytes += len(output)

    try:
        for idat in idat_parts:
            for start in range(0, len(idat), _DECOMPRESS_CHUNK):
                if time.monotonic() >= deadline:
                    raise _TimeBudgetExceeded
                pending = bytes(idat[start:start + _DECOMPRESS_CHUNK])
                while pending:
                    output = decompressor.decompress(pending, _DECOMPRESS_CHUNK)
                    pending = decompressor.unconsumed_tail
                    consume(output)
                    if decompressor.unused_data:
                        raise _PngError("trailing_zlib_data")
                    if time.monotonic() >= deadline:
                        raise _TimeBudgetExceeded
                    if not pending and len(output) == _DECOMPRESS_CHUNK:
                        pending = b""
                        while True:
                            output = decompressor.decompress(b"", _DECOMPRESS_CHUNK)
                            consume(output)
                            if len(output) < _DECOMPRESS_CHUNK:
                                break
        while True:
            output = decompressor.decompress(b"", _DECOMPRESS_CHUNK)
            consume(output)
            if len(output) < _DECOMPRESS_CHUNK:
                break
    except zlib.error as exc:
        raise _PngError("invalid_zlib_stream") from exc

    if not decompressor.eof:
        raise _PngError("truncated_zlib_stream")
    if decompressor.unused_data or decompressor.unconsumed_tail:
        raise _PngError("trailing_zlib_data")
    if output_bytes != expected_bytes:
        raise _PngError("scanline_length_mismatch")
    return output_bytes, sorted(filter_types)


def _analyze_png(data: bytes, *, deadline: float, max_dimension: int, max_pixels: int,
                 pixel_budget: int, decompressed_budget: int) -> tuple[dict[str, Any], list[dict[str, str]], str, str | None, int, int]:
    ihdr, idat_parts, chunk_count = _parse_header(data, deadline)
    row_bytes = ihdr["rowBytes"]
    pixels = ihdr["pixels"]
    metrics = {
        "format": "PNG",
        "width": ihdr["width"],
        "height": ihdr["height"],
        "pixelCount": pixels,
        "bitDepth": ihdr["bitDepth"],
        "colorType": ihdr["colorType"],
        "channels": ihdr["channels"],
        "hasTransparency": ihdr["hasTransparency"],
        "compressedBytes": ihdr["compressedBytes"],
        "scanlineBytesPerRow": row_bytes,
        "chunkCount": chunk_count,
    }
    findings = []
    if ihdr["width"] > max_dimension or ihdr["height"] > max_dimension or pixels > max_pixels:
        findings.append({
            "code": "DIMENSION_REVIEW",
            "severity": "info",
            "message": "PNG dimensions exceed a configured review threshold; this is not an engine limit.",
        })
    if ihdr["interlace"] == 1:
        return metrics, findings + [{
            "code": "UNSUPPORTED_PNG",
            "severity": "info",
            "message": "Adam7-interlaced PNG structure was read, but its raster stream was not validated.",
        }], "unsupported", "interlaced_png", 0, 0
    if pixels > MAX_PIXELS_PER_FILE:
        metrics["status"] = "oversize"
        return metrics, findings + [{
            "code": "PIXEL_LIMIT",
            "severity": "info",
            "message": "PNG exceeds the per-file pixel-analysis bound; raster data was not decompressed.",
        }], "oversize", "image_pixel_limit", 0, 0
    if pixels > pixel_budget:
        metrics["status"] = "skipped"
        return metrics, findings + [{
            "code": "TOTAL_PIXEL_BUDGET",
            "severity": "info",
            "message": "Further PNGs exceed the total pixel-analysis budget for this audit.",
        }], "skipped", "total_pixel_limit", 0, 0
    decoded_bytes, filter_types = _validate_scanline_stream(
        ihdr, idat_parts, deadline, decompressed_budget)
    metrics["decodedBytes"] = decoded_bytes
    metrics["scanlineFilterTypes"] = filter_types
    metrics["status"] = "analyzed"
    return metrics, findings, "analyzed", None, pixels, decoded_bytes


def audit_png_assets(root: Path, *, file_limit: int = DEFAULT_FILE_LIMIT, cursor: int = 0,
                     limit: int = 100, time_budget_seconds: float = 20.0,
                     max_dimension: int = 4096, max_pixels: int = 8_388_608) -> dict[str, Any]:
    """Inspect bounded PNG structure and dimensions without returning pixel data."""
    if isinstance(file_limit, bool) or not isinstance(file_limit, int) or not 1 <= file_limit <= MAX_FILES:
        raise ValueError("maxFiles must be an integer between 1 and 500")
    if isinstance(cursor, bool) or not isinstance(cursor, int) or not 0 <= cursor <= MAX_CURSOR:
        raise ValueError("cursor must be an integer between 0 and 100000")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_PAGE_SIZE:
        raise ValueError("limit must be an integer between 1 and 200")
    if isinstance(max_dimension, bool) or not isinstance(max_dimension, int) or not 1 <= max_dimension <= 16_384:
        raise ValueError("maxDimension must be an integer between 1 and 16384")
    if isinstance(max_pixels, bool) or not isinstance(max_pixels, int) or not 1 <= max_pixels <= MAX_PIXELS_PER_FILE:
        raise ValueError("maxPixels must be an integer between 1 and 16777216")
    time_budget_seconds = _finite_number(time_budget_seconds, "timeBudgetSeconds", 1, MAX_TIME_BUDGET_SECONDS)

    root = Path(root).resolve()
    if not root.is_dir():
        raise ValueError("localDir must be an existing directory")
    started = time.monotonic()
    deadline = started + time_budget_seconds
    discovery = _discover_pngs(root, file_limit, deadline)
    rows: list[dict[str, Any]] = []
    total_bytes = 0
    total_pixels = 0
    total_decompressed_bytes = 0
    files_analyzed = 0
    invalid_files = 0
    unsupported_files = 0
    unreadable_files = 0
    oversize_files = 0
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
                    row["findings"] = [{"code": "UNREADABLE_PNG", "severity": "info",
                                        "message": "PNG path did not resolve to a regular file."}]
                elif metadata.st_size > MAX_FILE_BYTES:
                    oversize_files += 1
                    truncated_reason = truncated_reason or "file_size_limit"
                    row["reason"] = "file_size_limit"
                    row["findings"] = [{"code": "FILE_TOO_LARGE", "severity": "info",
                                        "message": "PNG exceeds the per-file analysis limit."}]
                elif total_bytes + metadata.st_size > MAX_TOTAL_BYTES:
                    row["reason"] = "total_byte_budget"
                    row["findings"] = [{"code": "TOTAL_BYTE_BUDGET", "severity": "info",
                                        "message": "Further PNGs exceed the total byte-analysis budget."}]
                    truncated_reason = truncated_reason or "total_byte_budget"
                else:
                    data = file_obj.read(min(MAX_FILE_BYTES, MAX_TOTAL_BYTES - total_bytes) + 1)
                    if len(data) > MAX_FILE_BYTES:
                        oversize_files += 1
                        truncated_reason = truncated_reason or "file_size_limit"
                        row["reason"] = "file_size_limit"
                        row["findings"] = [{"code": "FILE_TOO_LARGE", "severity": "info",
                                            "message": "PNG exceeds the per-file analysis limit."}]
                    elif len(data) > MAX_TOTAL_BYTES - total_bytes:
                        truncated_reason = truncated_reason or "total_byte_budget"
                        row["reason"] = "total_byte_budget"
                        row["findings"] = [{"code": "TOTAL_BYTE_BUDGET", "severity": "info",
                                            "message": "Further PNGs exceed the total byte-analysis budget."}]
                    else:
                        total_bytes += len(data)
                        try:
                            metrics, file_findings, status, reason, pixels_read, decoded = _analyze_png(
                                data, deadline=deadline, max_dimension=max_dimension, max_pixels=max_pixels,
                                pixel_budget=MAX_TOTAL_PIXELS - total_pixels,
                                decompressed_budget=MAX_TOTAL_DECOMPRESSED_BYTES - total_decompressed_bytes,
                            )
                        except _TimeBudgetExceeded:
                            truncated_reason = truncated_reason or "time_budget"
                            row["status"] = "partial"
                            row["reason"] = "time_budget"
                            row["findings"] = [{"code": "TIME_BUDGET", "severity": "info",
                                                "message": "PNG structure or raster validation stopped at the time limit."}]
                            rows.append(row)
                            break
                        except _OversizePng as exc:
                            metrics = {"format": "PNG", "status": "oversize"}
                            file_findings = [{"code": "DECODED_BYTE_LIMIT", "severity": "info",
                                              "message": "PNG exceeds the per-file decompressed-data limit."}]
                            status = "oversize"
                            reason = str(exc)
                            pixels_read = 0
                            decoded = 0
                        except _AuditBudgetExceeded as exc:
                            metrics = {"format": "PNG", "status": "skipped"}
                            file_findings = [{"code": "TOTAL_DECODED_BUDGET", "severity": "info",
                                              "message": "Further PNGs exceed the total decompressed-data budget."}]
                            status = "skipped"
                            reason = str(exc)
                            pixels_read = 0
                            decoded = 0
                        except _UnsupportedPng as exc:
                            metrics = {"format": "PNG", "status": "unsupported"}
                            file_findings = [{"code": "UNSUPPORTED_PNG", "severity": "info",
                                              "message": "PNG uses a feature outside the bounded structural audit."}]
                            status = "unsupported"
                            reason = str(exc)
                            pixels_read = 0
                            decoded = 0
                        except (_PngError, ValueError, struct.error, zlib.error) as exc:
                            metrics = {"format": "PNG", "status": "invalid"}
                            file_findings = [{"code": "INVALID_PNG", "severity": "warning",
                                              "message": "PNG signature, chunk structure, checksum or raster stream is invalid."}]
                            status = "invalid"
                            reason = str(exc) if isinstance(exc, _PngError) else "malformed_png"
                            pixels_read = 0
                            decoded = 0
                        row["status"] = status
                        row["metrics"] = metrics
                        row["findings"] = file_findings
                        if status == "analyzed":
                            files_analyzed += 1
                            total_pixels += pixels_read
                            total_decompressed_bytes += decoded
                        elif status == "invalid":
                            invalid_files += 1
                            row["reason"] = reason
                        elif status == "unsupported":
                            unsupported_files += 1
                            row["reason"] = reason
                        elif status == "oversize":
                            oversize_files += 1
                            truncated_reason = truncated_reason or reason
                            row["reason"] = reason
                        elif status == "skipped":
                            truncated_reason = truncated_reason or reason
                            row["reason"] = reason
                            rows.append(row)
                            break
        except OSError:
            unreadable_files += 1
            row["reason"] = "unreadable_file"
            row["findings"] = [{"code": "UNREADABLE_PNG", "severity": "info",
                                "message": "PNG file could not be safely opened."}]
        finally:
            if descriptor is not None:
                os.close(descriptor)
        rows.append(row)
        if truncated_reason in ("time_budget", "total_byte_budget", "total_pixel_limit"):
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
                invalid_files == 0 and unsupported_files == 0 and unreadable_files == 0 and
                oversize_files == 0 and discovery["unreadableDirectories"] == 0 and
                discovery["skippedSymlinks"] == 0)
    return {
        "ok": True,
        "coverage": {
            "filesSelected": len(discovery["files"]),
            "filesReported": len(rows),
            "filesAnalyzed": files_analyzed,
            "bytesAnalyzed": total_bytes,
            "pixelsAnalyzed": total_pixels,
            "decompressedBytes": total_decompressed_bytes,
            "maxTotalBytes": MAX_TOTAL_BYTES,
            "maxFileBytes": MAX_FILE_BYTES,
            "maxPixelsPerFile": MAX_PIXELS_PER_FILE,
            "maxTotalPixels": MAX_TOTAL_PIXELS,
            "maxTotalDecompressedBytes": MAX_TOTAL_DECOMPRESSED_BYTES,
            "invalidFiles": invalid_files,
            "unsupportedFiles": unsupported_files,
            "unreadableFiles": unreadable_files,
            "oversizeFiles": oversize_files,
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
        "thresholds": {"maxDimension": max_dimension, "maxPixels": max_pixels},
        "limits": [
            f"Scans at most {MAX_FILES} PNG files, {MAX_DIRECTORY_ENTRIES} directory entries and {MAX_DIRECTORIES} directories.",
            f"Reads at most {MAX_FILE_BYTES} bytes per file and {MAX_TOTAL_BYTES} bytes per audit; validates at most {MAX_PIXELS_PER_FILE} pixels per file and {MAX_TOTAL_PIXELS} pixels total.",
            f"PNG zlib output is capped at {MAX_DECOMPRESSED_BYTES} bytes per file and {MAX_TOTAL_DECOMPRESSED_BYTES} bytes per audit, within 30 seconds.",
            "Dimension findings are review signals, not Roblox upload or rendering limits; interlaced and animated PNGs are reported unsupported.",
            "The audit validates required PNG chunk ordering, CRCs and non-interlaced scanline framing; it does not render pixels or judge visual design.",
            "Image bytes and absolute paths are never returned; paths are relative to localDir.",
        ],
    }
