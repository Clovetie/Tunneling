"""Persistent Studio time tracking for the Developer Edition panel.

The timer is intentionally small and local to the bridge state directory. It does
not access Roblox or infer playtime from presence: an operator explicitly starts
and stops a session. All mutations are serialized and writes are atomic.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

MAX_SESSIONS = 200
_LOCK = threading.RLock()


def _now() -> float:
    return time.time()


def _iso(value: float) -> str:
    return datetime.fromtimestamp(value, timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _path() -> Path:
    raw = os.environ.get("BRIDGE_STATE_DIR")
    root = Path(raw).expanduser().resolve() if raw else Path(__file__).resolve().parent / "bridge_state"
    return root / "developer" / "time.json"


def _empty() -> dict:
    return {"running": False, "startedAt": None, "accumulatedSeconds": 0.0, "sessions": []}


def _read() -> dict:
    path = _path()
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _empty()
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Studio timer state is invalid: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError("Studio timer state must be an object")
    result = _empty()
    result["running"] = value.get("running") is True
    result["startedAt"] = value.get("startedAt") if isinstance(value.get("startedAt"), (int, float)) else None
    accumulated = value.get("accumulatedSeconds", 0)
    if isinstance(accumulated, bool) or not isinstance(accumulated, (int, float)) or accumulated < 0:
        raise ValueError("Studio timer accumulatedSeconds must be a non-negative number")
    result["accumulatedSeconds"] = float(accumulated)
    sessions = value.get("sessions", [])
    if not isinstance(sessions, list):
        raise ValueError("Studio timer sessions must be an array")
    result["sessions"] = sessions[-MAX_SESSIONS:]
    if result["running"] and result["startedAt"] is None:
        raise ValueError("running Studio timer is missing its start time")
    return result


def _write(state: dict) -> None:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(state, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    temporary_name = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".time-", suffix=".tmp", delete=False) as handle:
            temporary_name = handle.name
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, path)
    finally:
        if temporary_name and os.path.exists(temporary_name):
            os.unlink(temporary_name)


def _snapshot(state: dict, now: float = None) -> dict:
    now = _now() if now is None else now
    elapsed = float(state["accumulatedSeconds"])
    if state["running"] and state["startedAt"] is not None:
        elapsed += max(0.0, now - float(state["startedAt"]))
    return {
        "ok": True,
        "running": bool(state["running"]),
        "startedAt": _iso(float(state["startedAt"])) if state["startedAt"] is not None else None,
        "elapsedSeconds": round(elapsed, 3),
        "accumulatedSeconds": round(float(state["accumulatedSeconds"]), 3),
        "sessionCount": len(state["sessions"]),
        "sessions": list(reversed(state["sessions"][-20:])),
        "note": "Explicit operator timer; not an automatic Roblox playtime measurement.",
    }


def handle_request(args: dict) -> dict:
    if not isinstance(args, dict):
        raise ValueError("timer request must be an object")
    action = str(args.get("action") or "status").strip().lower()
    if action not in ("status", "start", "stop", "reset"):
        raise ValueError("timer action must be status, start, stop or reset")
    with _LOCK:
        state = _read()
        now = _now()
        if action == "start":
            if not state["running"]:
                state["running"] = True
                state["startedAt"] = now
                _write(state)
        elif action == "stop":
            if state["running"] and state["startedAt"] is not None:
                started = float(state["startedAt"])
                duration = max(0.0, now - started)
                note = str(args.get("note") or "Studio session")[:200]
                state["sessions"].append({
                    "id": uuid.uuid4().hex[:12], "startedAt": _iso(started), "endedAt": _iso(now),
                    "durationSeconds": round(duration, 3), "note": note,
                })
                state["sessions"] = state["sessions"][-MAX_SESSIONS:]
                state["accumulatedSeconds"] = float(state["accumulatedSeconds"]) + duration
                state["running"] = False
                state["startedAt"] = None
                _write(state)
        elif action == "reset":
            state = _empty()
            _write(state)
        return _snapshot(state, now)


def is_read_only(args: dict) -> bool:
    if not isinstance(args, dict):
        return False
    return str(args.get("action") or "status").strip().lower() == "status"
