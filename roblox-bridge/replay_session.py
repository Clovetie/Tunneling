#!/usr/bin/env python3
"""replay_session.py — replay a recorded bridge session against a fake peer.

A2 (2026-12-27): the bridge can record its poll/job/result stream
(`POST /api/recording`, or `ARENA_RECORD_SESSION=1`) with payloads, results
and tokens stripped out. This tool boots a throwaway bridge on an ephemeral
port, re-enqueues the recorded jobs in order (pacing compressed by --speed),
and drives them with fake edit/server/client peers that answer with the
recorded ok flags. It then asserts the bridge-side protocol sequence —
handed job kinds and completion ok flags — matches the recording.

That turns "operator-only, unverified against live Studio" protocol changes
into reproducible offline fixtures: record once, replay in CI forever. It
cannot prove Studio-side behavior (the fake peer returns stub results by
design); it proves the bridge's own queue/poll/result machinery handles the
recorded stream identically.

Usage:
    python3 replay_session.py recordings/session-20261227-120000.jsonl
    python3 replay_session.py session.jsonl --speed 100

Exit 0 when the replayed sequence matches the recording, else 1.
Zero dependencies (stdlib only, like the bridge).
"""

import argparse
import json
import queue
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from server import create_http_server  # noqa: E402

REPLAY_TOKEN = "replay-session-token"
REPLAY_PEER_DMS = ("edit", "server", "client")


def load_events(path) -> list:
    events = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                events.append(json.loads(line))
    return events


def _http_json(method: str, url: str, body=None, timeout: float = 20.0) -> dict:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8") or "{}")


def _peer_loop(base: str, dm: str, results_q: "queue.Queue", handed: list,
               stop: threading.Event):
    """Fake Studio peer: poll for work in one DataModel, answer from the recording."""
    peer_id = "replay-%s" % dm
    poll_url = ("%s/api/poll?token=%s&peer=%s&dm=%s&wait=1.0&placeId=0"
                % (base, REPLAY_TOKEN, peer_id, dm))
    while not stop.is_set():
        try:
            response = _http_json("GET", poll_url, timeout=10.0)
        except Exception:  # noqa: BLE001 - a dead bridge ends the loop via stop
            if stop.is_set():
                return
            time.sleep(0.1)
            continue
        job = response.get("job")
        if not job:
            continue
        handed.append({"id": job.get("id"), "type": job.get("type"), "dm": dm})
        try:
            expected = results_q.get(timeout=5.0)
        except queue.Empty:
            expected = {"ok": True}
        ok = bool(expected.get("ok", True))
        try:
            _http_json("POST", "%s/api/result?token=%s" % (base, REPLAY_TOKEN), {
                "id": job.get("id"),
                "ok": ok,
                "result": {"replayed": True},
                "error": expected.get("error") if not ok else None,
                "peerId": peer_id,
                "dm": dm,
            })
        except Exception:  # noqa: BLE001 - completion assertions catch the loss
            continue


def replay_events(events: list, speed: float = 20.0, job_timeout: float = 15.0) -> dict:
    """Replay recorded events against a throwaway bridge; compare sequences.

    Sequential pacing is deliberate: one outstanding job at a time keeps the
    handed/completed order deterministic, which is what CI needs. Recorded
    `job_queued` events drive enqueue order/kind/dm/priority; terminal
    `job_result` events supply the expected ok sequence.
    """
    queued = [e for e in events if e.get("type") == "job_queued"]
    results = [e for e in events if e.get("type") == "job_result" and e.get("terminal", True)]
    mismatches = []
    if len(results) != len(queued):
        mismatches.append(
            "recording has %d queued jobs but %d terminal results" % (len(queued), len(results)))

    results_q: "queue.Queue" = queue.Queue()
    for entry in results:
        results_q.put(entry)
    handed: list = []
    stop = threading.Event()
    state_dir = tempfile.mkdtemp(prefix="arena-replay-")
    httpd, state = create_http_server(
        host="127.0.0.1", port=0, token=REPLAY_TOKEN, state_dir=state_dir)
    base = "http://127.0.0.1:%d" % httpd.server_address[1]
    server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    server_thread.start()
    peers = []
    for dm in REPLAY_PEER_DMS:
        thread = threading.Thread(
            target=_peer_loop, args=(base, dm, results_q, handed, stop), daemon=True)
        thread.start()
        peers.append(thread)

    completed_ok: list = []
    try:
        previous_t = float(queued[0].get("t", 0.0)) if queued else 0.0
        for index, event in enumerate(queued):
            event_t = float(event.get("t", previous_t))
            delay = min(max(0.0, event_t - previous_t) / max(float(speed), 0.001), 0.5)
            previous_t = event_t
            if delay:
                time.sleep(delay)
            dm = str(event.get("dm") or "auto")
            try:
                job, done_evt = state.enqueue_job(
                    kind=str(event.get("kind") or "run_luau"),
                    dm=None if dm == "auto" else dm,
                    priority=int(event.get("priority", 5) or 5))
            except Exception as exc:  # noqa: BLE001 - reported as a mismatch below
                mismatches.append("job %d (%s) failed to enqueue: %s"
                                  % (index, event.get("kind"), exc))
                break
            if not done_evt.wait(job_timeout):
                mismatches.append("job %d (%s) never completed within %.0fs"
                                  % (index, event.get("kind"), job_timeout))
                break
            with state.lock:
                finished = state.jobs.get(job["id"]) or {}
            completed_ok.append(bool(finished.get("ok")))
    finally:
        stop.set()
        httpd.shutdown()
        httpd.server_close()

    handed_types = [entry["type"] for entry in handed]
    queued_types = [str(e.get("kind")) for e in queued]
    if handed_types != queued_types[:len(handed_types)]:
        mismatches.append("handed kinds %r differ from recorded queue order %r"
                          % (handed_types, queued_types))
    expected_ok = [bool(e.get("ok")) for e in results]
    if completed_ok != expected_ok[:len(completed_ok)]:
        mismatches.append("completed ok sequence %r differs from recorded %r"
                          % (completed_ok, expected_ok))
    return {
        "ok": not mismatches,
        "jobs": len(queued),
        "completed": len(completed_ok),
        "handedKinds": handed_types,
        "mismatches": mismatches,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("file", help="recorded session .jsonl (POST /api/recording output)")
    parser.add_argument("--speed", type=float, default=20.0,
                        help="timestamp compression factor (default 20x, capped 0.5s per gap)")
    args = parser.parse_args(argv)
    events = load_events(args.file)
    result = replay_events(events, speed=args.speed)
    print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
