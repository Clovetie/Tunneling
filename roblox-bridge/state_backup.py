"""Versioned, bounded backup/restore for the coordination bus only (stdlib)."""
from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path

FORMAT = "arena-bridge-state-backup"
VERSION = 1
MAX_BYTES = 8 * 1024 * 1024
ALLOWED = {"version", "saved", "seq", "agents", "messages", "events", "directChat", "pinnedDirectives", "tasks", "counters"}
_SECRET_KEY = re.compile(r"token|secret|password|credential|cookie|api.?key", re.I)


def _clean(value):
    if isinstance(value, dict):
        return {str(k): _clean(v) for k, v in value.items() if not _SECRET_KEY.search(str(k))}
    if isinstance(value, list):
        return [_clean(v) for v in value]
    if isinstance(value, str):
        # Redact common bearer/token assignments without changing ordinary text.
        return re.sub(r"(?i)\b(bearer\s+|token\s*[=:]\s*)[^\s,;]+", r"\1[redacted]", value)
    return value


def _validate_state(state):
    if not isinstance(state, dict):
        raise ValueError("backup state must be a JSON object")
    if not isinstance(state.get("seq", 0), int) or isinstance(state.get("seq", 0), bool):
        raise ValueError("state seq must be an integer")
    for field in ("agents", "messages", "events", "directChat", "pinnedDirectives", "tasks"):
        value = state.get(field, [])
        if not isinstance(value, list):
            raise ValueError(f"state field {field} must be a list")
        if len(value) > 5000:
            raise ValueError(f"state field {field} exceeds 5000 rows")
    if "tasks" in state:
        for row in state["tasks"]:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                raise ValueError("every task must be an object with a string id")
    return state


def create_backup(state_path, output_path):
    state_path, output_path = Path(state_path), Path(output_path)
    raw = json.loads(state_path.read_text(encoding="utf-8"))
    state = _validate_state({k: raw[k] for k in ALLOWED if k in raw})
    document = {"format": FORMAT, "formatVersion": VERSION, "created": __import__("time").time(),
                "includesCredentials": False, "state": _clean(state)}
    encoded = json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_BYTES:
        raise ValueError("backup exceeds 8 MiB limit")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(output_path, encoded)
    return {"ok": True, "path": str(output_path), "bytes": len(encoded), "formatVersion": VERSION,
            "includesCredentials": False}


def inspect_backup(backup_path):
    p = Path(backup_path)
    if p.stat().st_size > MAX_BYTES:
        raise ValueError("backup exceeds 8 MiB limit")
    doc = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(doc, dict) or doc.get("format") != FORMAT:
        raise ValueError("not an Arena bridge state backup")
    if doc.get("formatVersion") != VERSION:
        raise ValueError(f"unsupported backup format version: {doc.get('formatVersion')!r}")
    if doc.get("includesCredentials") is not False:
        raise ValueError("backup must not include credentials")
    state = _validate_state(doc.get("state"))
    unknown = set(state) - ALLOWED
    if unknown:
        raise ValueError("unsupported state fields: " + ", ".join(sorted(unknown)))
    return doc


def restore_backup(backup_path, state_path, *, dry_run=True, rollback_path=None):
    doc = inspect_backup(backup_path)
    target = Path(state_path)
    rollback = Path(rollback_path) if rollback_path is not None else target.with_name(target.name + ".pre-restore")
    if rollback.resolve() == target.resolve():
        raise ValueError("rollback path must differ from the state target")
    if dry_run:
        return {"ok": True, "dryRun": True, "formatVersion": VERSION,
                "target": str(target), "rollbackPath": str(rollback) if target.exists() else None,
                "fields": sorted(doc["state"]),
                "agents": len(doc["state"].get("agents", [])), "tasks": len(doc["state"].get("tasks", [])),
                "credentialsRestored": False}
    payload = dict(doc["state"])
    payload["version"] = "6.5.0"
    payload["saved"] = __import__("time").time()
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_BYTES:
        raise ValueError("restored state exceeds 8 MiB limit")
    target.parent.mkdir(parents=True, exist_ok=True)
    rollback_written = False
    if target.exists():
        if rollback.exists():
            raise FileExistsError(f"rollback file already exists; refusing to overwrite: {rollback}")
        prior = target.read_bytes()
        if len(prior) > MAX_BYTES:
            raise ValueError("current state exceeds 8 MiB rollback limit")
        _atomic_write(rollback, prior)
        rollback_written = True
    try:
        _atomic_write(target, encoded)
    except Exception:
        # The old state remains in the mode-0600 rollback file if replacement fails.
        raise
    return {"ok": True, "dryRun": False, "target": str(target),
            "rollbackPath": str(rollback) if rollback_written else None,
            "credentialsRestored": False}


def rollback_restore(state_path, *, apply=False, rollback_path=None):
    """Restore the pre-restore snapshot; preserve current state for recovery/redo."""
    target = Path(state_path)
    rollback = Path(rollback_path) if rollback_path is not None else target.with_name(target.name + ".pre-restore")
    if not target.exists() or not rollback.exists():
        raise FileNotFoundError("current state and pre-restore rollback file must both exist")
    prior = rollback.read_bytes()
    current = target.read_bytes()
    if len(prior) > MAX_BYTES or len(current) > MAX_BYTES:
        raise ValueError("state or rollback file exceeds 8 MiB limit")
    try:
        parsed = json.loads(prior.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("rollback file is not valid UTF-8 JSON") from exc
    _validate_state(parsed)
    redo = target.with_name(target.name + ".post-rollback")
    if not apply:
        return {"ok": True, "dryRun": True, "target": str(target),
                "rollbackPath": str(rollback), "redoPath": str(redo)}
    if redo.exists():
        raise FileExistsError(f"redo file already exists; refusing to overwrite: {redo}")
    _atomic_write(redo, current)
    try:
        _atomic_write(target, prior)
    except Exception:
        # Do not lose the recovery copy if the second atomic replacement fails.
        raise
    rollback.unlink()
    return {"ok": True, "dryRun": False, "target": str(target),
"redoPath": str(redo)}


def _atomic_write(path: Path, data: bytes):
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
    finally:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
