"""Versioned, bounded backup/restore for the coordination bus only (stdlib)."""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from pathlib import Path

FORMAT = "arena-bridge-state-backup"
VERSION = 1
MAX_BYTES = 8 * 1024 * 1024
ALLOWED = {
    "version", "saved", "seq", "agents", "messages", "events",
    "directChat", "pinnedDirectives", "tasks", "counters",
}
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


def _reject_symlink(path: Path, label: str) -> None:
    if path.is_symlink():
        raise ValueError(f"{label} must not be a symlink: {path}")


def _state_digest(state: dict) -> str:
    canonical = json.dumps(state, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _validate_state(state):
    if not isinstance(state, dict):
        raise ValueError("backup state must be a JSON object")
    if not isinstance(state.get("seq", 0), int) or isinstance(state.get("seq", 0), bool):
        raise ValueError("state seq must be an integer")
    if "counters" in state and not isinstance(state["counters"], dict):
        raise ValueError("state field counters must be an object")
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
    _reject_symlink(state_path, "state source")
    _reject_symlink(output_path, "backup destination")
    if state_path.stat().st_size > MAX_BYTES:
        raise ValueError("state source exceeds 8 MiB limit")
    raw = json.loads(state_path.read_text(encoding="utf-8"))
    state = _clean(_validate_state({k: raw[k] for k in ALLOWED if k in raw}))
    digest = _state_digest(state)
    document = {
        "format": FORMAT,
        "formatVersion": VERSION,
        "created": time.time(),
        "includesCredentials": False,
        "stateSha256": digest,
        "state": state,
    }
    encoded = json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_BYTES:
        raise ValueError("backup exceeds 8 MiB limit")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(output_path, encoded)
    return {
        "ok": True,
        "path": str(output_path),
        "bytes": len(encoded),
        "formatVersion": VERSION,
        "stateSha256": digest,
        "includesCredentials": False,
    }


def inspect_backup(backup_path):
    p = Path(backup_path)
    _reject_symlink(p, "backup file")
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
    if "stateSha256" in doc:
        expected = doc["stateSha256"]
        actual = _state_digest(state)
        if not isinstance(expected, str) or expected != actual:
            raise ValueError("backup stateSha256 mismatch (file may be corrupted or modified)")
    return doc


def verify_backup(backup_path):
    """Read-only verification summary for operators and release checklists."""
    p = Path(backup_path)
    doc = inspect_backup(p)
    state = doc["state"]
    return {
        "ok": True,
        "path": str(p),
        "bytes": p.stat().st_size,
        "formatVersion": doc["formatVersion"],
        "checksumVerified": "stateSha256" in doc,
        "stateSha256": _state_digest(state),
        "includesCredentials": False,
        "counts": {
            "agents": len(state.get("agents", [])),
            "tasks": len(state.get("tasks", [])),
            "messages": len(state.get("messages", [])),
            "directChat": len(state.get("directChat", [])),
            "pinnedDirectives": len(state.get("pinnedDirectives", [])),
            "events": len(state.get("events", [])),
        },
    }


def restore_backup(backup_path, state_path, *, dry_run=True, rollback_path=None):
    doc = inspect_backup(backup_path)
    target = Path(state_path)
    rollback = Path(rollback_path) if rollback_path is not None else target.with_name(target.name + ".pre-restore")
    _reject_symlink(target, "state target")
    _reject_symlink(rollback, "rollback file")
    if rollback.resolve() == target.resolve():
        raise ValueError("rollback path must differ from the state target")
    if dry_run:
        return {
            "ok": True,
            "dryRun": True,
            "formatVersion": VERSION,
            "checksumVerified": "stateSha256" in doc,
            "target": str(target),
            "rollbackPath": str(rollback) if target.exists() else None,
            "fields": sorted(doc["state"]),
            "agents": len(doc["state"].get("agents", [])),
            "tasks": len(doc["state"].get("tasks", [])),
            "credentialsRestored": False,
        }
    payload = dict(doc["state"])
    payload["version"] = "7.0.0"
    payload["saved"] = time.time()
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
    # Any failure replacing target leaves the old state intact in the mode-0600 rollback file.
    _atomic_write(target, encoded)
    return {
        "ok": True,
        "dryRun": False,
        "target": str(target),
        "rollbackPath": str(rollback) if rollback_written else None,
        "credentialsRestored": False,
    }


def rollback_restore(state_path, *, apply=False, rollback_path=None):
    """Restore the pre-restore snapshot; preserve current state for recovery/redo."""
    target = Path(state_path)
    rollback = Path(rollback_path) if rollback_path is not None else target.with_name(target.name + ".pre-restore")
    _reject_symlink(target, "state target")
    _reject_symlink(rollback, "rollback file")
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
    _reject_symlink(redo, "redo file")
    if not apply:
        return {
            "ok": True,
            "dryRun": True,
            "target": str(target),
            "rollbackPath": str(rollback),
            "redoPath": str(redo),
        }
    if redo.exists():
        raise FileExistsError(f"redo file already exists; refusing to overwrite: {redo}")
    _atomic_write(redo, current)
    # Any failure replacing target leaves the recovery copy intact in redo.
    _atomic_write(target, prior)
    rollback.unlink()
    return {"ok": True, "dryRun": False, "target": str(target), "redoPath": str(redo)}


def _atomic_write(path: Path, data: bytes):
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    finally:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
