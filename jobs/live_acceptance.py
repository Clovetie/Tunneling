#!/usr/bin/env python3
"""
live_acceptance.py — G7 acceptance & V7 release-gate runner (stdlib-only).

Talks to a *running* bridge (local or through the public tunnel) and records the
evidence unit tests cannot produce: a real Studio peer, a real public URL, and
the V7 server-DM acceptance checks B1–B7 from `docs/RELEASE_CHECKLIST.md` §1.

Default G7 run:
    python3 jobs/live_acceptance.py --url http://127.0.0.1:8077 --token "$BRIDGE_TOKEN"

V7 release gate (B1–B7 against a live Roblox Studio play session):
    python3 jobs/live_acceptance.py --v7-gate --url http://127.0.0.1:8077 \
        --token "$BRIDGE_TOKEN" --markdown-out handoff/v7-gate.md

Offline V7 plan & local bundled Luau binary check (B7 only; never fakes live passes):
    python3 jobs/live_acceptance.py --v7-plan

Every check reports pass / fail / skipped with the exact reason, and all outputs
redact bearer credentials and the supplied operator token.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = ROOT / "roblox-bridge" / "tools"
TARGET_LUAU_VERSION = "0.748"
PRE_0748_HASHES = {
    "luau-compile": "368275680550bfc1c4e982369591c9c1b507c867dd6eba351ecf9ea1e1ad6831",
    "luau-analyze": "e63e1b55b1156b6d071414c53ba5646648dca61fa756805a59de93fd9af2b7f9",
}
_NET_ERRORS = (urllib.error.URLError, urllib.error.HTTPError, OSError, ValueError, RuntimeError, TimeoutError)
_TOKEN_RE = re.compile(r"(?i)\b(bearer\s+|token\s*[=:]\s*|x-arena-token\s*:\s*)[^\s,;\"']+")

TEN_SEC_PROBE_LUAU = (
    "local t0 = os.clock(); task.wait(10); "
    "return {elapsed = os.clock() - t0, serverTime = workspace:GetServerTimeNow()}"
)
CLOCK_PROBE_LUAU = (
    "local t0 = os.clock(); local s0 = workspace:GetServerTimeNow(); "
    "task.wait(2); "
    "return {elapsed = os.clock() - t0, serverDelta = workspace:GetServerTimeNow() - s0}"
)
RESPAWN_PROBE_LUAU = (
    "local Players = game:GetService('Players'); "
    "local p = Players:GetPlayers()[1]; "
    "if not p then return {skipped = true, reason = 'no player in playtest session'} end; "
    "local char = p.Character; "
    "local hum = char and char:FindFirstChildOfClass('Humanoid'); "
    "if not hum then return {skipped = true, reason = 'player has no active Humanoid'} end; "
    "local removed, added = false, false; local conns = {}; "
    "table.insert(conns, p.CharacterRemoving:Connect(function() removed = true end)); "
    "table.insert(conns, p.CharacterAdded:Connect(function() added = true end)); "
    "local t0 = os.clock(); hum.Health = 0; "
    "while (not added) and (os.clock() - t0) < 15 do task.wait(0.2) end; "
    "for _, c in ipairs(conns) do c:Disconnect() end; "
    "return {removed = removed, respawned = added, elapsed = os.clock() - t0}"
)
EDIT_DM_PROBE_LUAU = (
    "local rs = game:GetService('RunService'); "
    "return {ok = true, isEdit = rs:IsEdit(), isServer = rs:IsServer()}"
)
TIMEOUT_PROBE_LUAU = "task.wait(12); return {unexpected = true}"


def sanitize_text(text, secret=""):
    """Strip explicit operator token and common bearer/token patterns from evidence output."""
    out = str(text)
    if secret:
        out = out.replace(secret, "[redacted]")
    return _TOKEN_RE.sub(r"\1[redacted]", out)


def sanitize_obj(value, secret=""):
    if isinstance(value, dict):
        cleaned = {}
        for k, v in value.items():
            if re.search(r"token|secret|password|authorization|cookie", str(k), re.I):
                cleaned[k] = "[redacted]"
            else:
                cleaned[k] = sanitize_obj(v, secret)
        return cleaned
    if isinstance(value, list):
        return [sanitize_obj(v, secret) for v in value]
    if isinstance(value, str):
        return sanitize_text(value, secret)
    return value


def http_json(base, path, token=None, method="GET", body=None, timeout=20):
    url = base.rstrip("/") + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read().decode("utf-8")
    return json.loads(raw) if raw.strip().startswith(("{", "[")) else raw


def mcp_call_raw(base, token, name, arguments, timeout=90):
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }
    result = http_json(base, "/mcp", token=token, method="POST", body=payload, timeout=timeout)
    if "error" in result:
        return {"isError": True, "error": result["error"].get("message") or "MCP error", "raw": result["error"]}
    content = result.get("result", {})
    text = (content.get("content") or [{}])[0].get("text", "{}")
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = {"text": text}
    return {"isError": bool(content.get("isError")), "data": parsed}


def mcp_call(base, token, name, arguments, timeout=90):
    res = mcp_call_raw(base, token, name, arguments, timeout=timeout)
    if res.get("isError"):
        detail = res.get("error") or json.dumps(res.get("data"))[:300]
        raise RuntimeError(detail)
    return res.get("data")


def check_bundled_luau(tools_dir=TOOLS_DIR, target_version=TARGET_LUAU_VERSION):
    """B7: verify bundled Luau binaries against pinned version metadata (never guesses 0.748)."""
    tools_dir = Path(tools_dir)
    binaries = {}
    for name in ("luau-compile", "luau-analyze"):
        path = tools_dir / name
        if not path.is_file():
            return {
                "ok": False,
                "status": "fail",
                "detail": f"missing bundled binary: {path}",
                "binaries": binaries,
            }
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        binaries[name] = {
            "sha256": digest,
            "executable": os.access(path, os.X_OK),
            "matchesPre0748Baseline": digest == PRE_0748_HASHES.get(name),
        }

    stamp_path = tools_dir / "luau-version.txt"
    if not stamp_path.is_file():
        return {
            "ok": False,
            "status": "fail",
            "detail": (
                f"bundled Luau binaries are NOT verified as {target_version} "
                f"(luau-version.txt absent; run roblox-bridge/tools/install_luau_linux.sh)"
            ),
            "binaries": binaries,
        }
    meta = {}
    for line in stamp_path.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            meta[k.strip()] = v.strip()
    if meta.get("version") != target_version:
        return {
            "ok": False,
            "status": "fail",
            "detail": f"luau-version.txt reports {meta.get('version')!r}, expected {target_version!r}",
            "binaries": binaries,
        }
    for name, info in binaries.items():
        if info["matchesPre0748Baseline"]:
            return {
                "ok": False,
                "status": "fail",
                "detail": f"{name} still has pre-{target_version} SHA-256 ({info['sha256'][:12]}...)",
                "binaries": binaries,
            }
        if meta.get(name) != info["sha256"]:
            return {
                "ok": False,
                "status": "fail",
                "detail": f"{name} SHA-256 does not match luau-version.txt",
                "binaries": binaries,
            }
        if not info["executable"]:
            return {
                "ok": False,
                "status": "fail",
                "detail": f"{name} is not executable (run roblox-bridge/tools/fix-perms.sh)",
                "binaries": binaries,
            }
    return {
        "ok": True,
        "status": "pass",
        "detail": f"bundled luau-compile & luau-analyze verified as official Luau {target_version}",
        "binaries": binaries,
    }


def render_markdown(evidence):
    """Render a sanitized Markdown summary table ready to paste into V7_STATUS.md."""
    lines = [
        f"### {evidence.get('kind', 'live-acceptance')} — {evidence.get('generated', '')}",
        "",
        f"- **Target**: `{evidence.get('url', '')}`",
        f"- **Verdict**: `{evidence.get('verdict', 'unknown')}` "
        f"({evidence['counts']['pass']} pass / {evidence['counts']['fail']} fail / {evidence['counts']['skipped']} skip)",
        f"- **Duration**: {evidence.get('durationSec', 0)}s",
        "",
        "| Check | Status | Detail |",
        "|---|---|---|",
    ]
    for step in evidence.get("steps", []):
        name = str(step.get("step", "")).replace("|", "\\|")
        status = str(step.get("status", "")).upper()
        detail = str(step.get("detail", "")).replace("\n", " ").replace("|", "\\|")
        lines.append(f"| `{name}` | **{status}** | {detail} |")
    lines.append("")
    return "\n".join(lines)


def _extract_probe_fields(payload):
    if not isinstance(payload, dict):
        return {}
    # Inline MCP results nest the Luau return table at value.result
    # ({"value": {"ok": true, "result": {"elapsed": ...}}}); get_job/legacy
    # shapes put it flat in result, older ones flat in value. Prefer the
    # innermost table and fall back outward.
    value = payload.get("value")
    if isinstance(value, dict):
        inner = value.get("result")
        result_val = inner if isinstance(inner, dict) else value
    else:
        top = payload.get("result")
        result_val = top if isinstance(top, dict) else {}
    # jobId / auditSeq / claimed peer are not dedicated JSON fields: the job id
    # appears in _log lines ("job 36737682bab1 ok (10005ms)") and failures carry
    # them inside the error string ("probe_timeout: ...; job=X; auditSeq=30;
    # claimedBy=peer"). Parse them so correlation is truthful about what the
    # bridge actually reports.
    logs = payload.get("_logs")
    log_text = " ".join(str(x) for x in logs) if isinstance(logs, list) else str(logs or "")
    error_text = str(payload.get("error") or "")
    haystack = f"{log_text} {error_text}"
    job_id = payload.get("jobId") or payload.get("id")
    if not job_id:
        m = re.search(r"job[= ]([0-9a-fA-F]{6,})", haystack)
        job_id = m.group(1) if m else None
    audit_seq = payload.get("auditSeq")
    if audit_seq is None:
        m = re.search(r"auditSeq=(\d+)", haystack)
        audit_seq = int(m.group(1)) if m else None
    peer_id = payload.get("peerId") or payload.get("peer")
    if not peer_id:
        m = re.search(r"claimedBy=([\w-]+)", haystack)
        peer_id = m.group(1) if m else None
    if error_text.startswith("probe_timeout"):
        error_code = "probe_timeout"
    elif error_text.startswith("peer_gone"):
        error_code = "peer_gone"
    else:
        error_code = payload.get("code") or payload.get("errorCode") or payload.get("reason")
    return {
        "status": payload.get("status") or ("done" if payload.get("ok") else "error"),
        "peerId": peer_id,
        "jobId": job_id,
        "auditSeq": audit_seq,
        "errorCode": error_code,
        "error": payload.get("error"),
        "value": result_val,
    }


def _make_recorder(steps, token, quiet=False):
    def record(name, status, detail, data=None):
        clean_detail = sanitize_text(detail, token)
        clean_data = sanitize_obj(data, token) if data is not None else None
        steps.append({"step": name, "status": status, "detail": clean_detail, "data": clean_data})
        if not quiet:
            mark = {"pass": "PASS", "fail": "FAIL", "skipped": "SKIP"}[status]
            print(f"[{mark}] {name}: {clean_detail}")
        return status == "pass"

    return record


def run_v7_plan(tools_dir=TOOLS_DIR, quiet=False):
    """Offline V7 release-gate preview: lists live B1–B6 requirements and runs B7 locally."""
    steps = []
    record = _make_recorder(steps, "", quiet=quiet)
    for code, desc in (
        ("B1-server-peer-ready", "requires live Studio play session: server-DM peer online and idle"),
        ("B2-server-probe-10s", "requires live Studio play session: 10s execute_luau dm='server' with auditSeq"),
        ("B3-respawn-and-clock", "requires live Studio play session: bounded death/respawn + clock-progression probes"),
        ("B4-repeatability-5x", "requires live Studio play session: 5x 10s server probes tracking peerId/busy/auditSeq"),
        ("B5-failure-truthfulness", "requires live Studio play session: no_peer, probe_timeout, and peer_gone with auditSeq"),
        ("B6-edit-dm-and-ping", "requires live Studio session: edit-DM execute_luau + server ping regression"),
    ):
        record(code, "skipped", f"offline plan only — {desc}")
    b7 = check_bundled_luau(tools_dir=tools_dir)
    record("B7-bundled-luau-0.748", b7["status"], b7["detail"], b7["binaries"])
    return steps


def run_v7_gate(
    base,
    token,
    *,
    repeat=5,
    probe_timeout=60,
    check_no_peer=False,
    tools_dir=TOOLS_DIR,
    quiet=False,
):
    """Run V7 checklist §1 (B1–B7) against a live running bridge."""
    steps = []
    record = _make_recorder(steps, token, quiet=quiet)
    probe_timeout = max(30, min(int(probe_timeout), 120))
    repeat = max(1, min(int(repeat), 20))
    http_wait = probe_timeout + 20

    # Pre-check bridge reachability
    try:
        health = http_json(base, "/api/health", timeout=15)
    except _NET_ERRORS as exc:
        record("B0-bridge-reachable", "fail", f"{base} did not answer /api/health: {exc}")
        b7 = check_bundled_luau(tools_dir=tools_dir)
        record("B7-bundled-luau-0.748", b7["status"], b7["detail"], b7["binaries"])
        return steps, True
    record(
        "B0-bridge-reachable",
        "pass",
        f"v{health.get('version')} · tools {health.get('mcp_tools')} · auth {health.get('authMode', 'unknown')}",
        {"version": health.get("version"), "mcp_tools": health.get("mcp_tools")},
    )

    # B1: server-DM peer readiness (online + idle before sending jobs)
    server_peers = []
    try:
        peers_resp = http_json(base, "/api/peers", token=token, timeout=15)
        peer_rows = peers_resp.get("peers") or []
        server_peers = [p for p in peer_rows if str(p.get("dm") or "").lower() == "server"]
    except _NET_ERRORS as exc:
        record("B1-server-peer-ready", "fail", f"/api/peers failed: {exc}")
        peer_rows = []

    if check_no_peer:
        res = mcp_call_raw(base, token, "execute_luau", {"dm": "server", "code": "return 1", "timeout": 30}, timeout=45)
        fields = _extract_probe_fields(res.get("data"))
        raw_text = json.dumps(res).lower()
        ok = res.get("isError") and "no_peer" in raw_text
        record(
            "B5a-no-peer",
            "pass" if ok else "fail",
            f"isError={res.get('isError')} code={fields.get('errorCode')} auditSeq={fields.get('auditSeq')}",
            fields,
        )
        b7 = check_bundled_luau(tools_dir=tools_dir)
        record("B7-bundled-luau-0.748", b7["status"], b7["detail"], b7["binaries"])
        return steps, False

    ready_server = [
        p for p in server_peers
        if p.get("online", True) and not p.get("busy", False)
    ]
    if ready_server:
        summary = ", ".join(f"{p.get('peerId') or p.get('id')}(idle)" for p in ready_server[:4])
        record("B1-server-peer-ready", "pass", f"{len(ready_server)} idle online server peer(s): {summary}", ready_server)
    elif server_peers:
        record("B1-server-peer-ready", "fail", f"{len(server_peers)} server peer(s) found but none online+idle", server_peers)
    else:
        record("B1-server-peer-ready", "fail", "no server-DM peer connected (start a Roblox Studio play session)")

    # B2: 10s server probe
    if not server_peers:
        record("B2-server-probe-10s", "skipped", "no server-DM peer connected")
        record("B3-respawn-and-clock", "skipped", "no server-DM peer connected")
        record("B4-repeatability-5x", "skipped", "no server-DM peer connected")
        record("B5-failure-truthfulness", "skipped", "run with --check-no-peer to verify no_peer, or start playtest for probe_timeout")
    else:
        try:
            b2_raw = mcp_call(
                base, token, "execute_luau",
                {"dm": "server", "timeout": probe_timeout, "code": TEN_SEC_PROBE_LUAU},
                timeout=http_wait,
            )
            f2 = _extract_probe_fields(b2_raw)
            elapsed = f2["value"].get("elapsed")
            ok = isinstance(elapsed, (int, float)) and elapsed >= 9.5 and f2["status"] == "done"
            record(
                "B2-server-probe-10s",
                "pass" if ok else "fail",
                f"status={f2['status']} elapsed={elapsed}s peer={f2['peerId']} job={f2['jobId']} auditSeq={f2['auditSeq']}",
                f2,
            )
        except _NET_ERRORS as exc:
            record("B2-server-probe-10s", "fail", str(exc))

        # B3: clock progression + bounded death/respawn
        try:
            clk = mcp_call(
                base, token, "execute_luau",
                {"dm": "server", "timeout": probe_timeout, "code": CLOCK_PROBE_LUAU},
                timeout=http_wait,
            )
            fc = _extract_probe_fields(clk)
            clk_ok = isinstance(fc["value"].get("elapsed"), (int, float)) and fc["value"]["elapsed"] >= 1.5
            rsp = mcp_call(
                base, token, "execute_luau",
                {"dm": "server", "timeout": probe_timeout, "code": RESPAWN_PROBE_LUAU},
                timeout=http_wait,
            )
            fr = _extract_probe_fields(rsp)
            rsp_val = fr["value"]
            if rsp_val.get("skipped"):
                record(
                    "B3-respawn-and-clock",
                    "skipped",
                    f"clock_ok={clk_ok} (elapsed={fc['value'].get('elapsed')}s); respawn skipped: {rsp_val.get('reason')}",
                    {"clock": fc, "respawn": fr},
                )
            else:
                rsp_ok = bool(rsp_val.get("removed")) and bool(rsp_val.get("respawned"))
                record(
                    "B3-respawn-and-clock",
                    "pass" if (clk_ok and rsp_ok) else "fail",
                    f"clock_elapsed={fc['value'].get('elapsed')}s removed={rsp_val.get('removed')} "
                    f"respawned={rsp_val.get('respawned')} respawn_elapsed={rsp_val.get('elapsed')}s",
                    {"clock": fc, "respawn": fr},
                )
        except _NET_ERRORS as exc:
            record("B3-respawn-and-clock", "fail", str(exc))

        # B4: repeatability (default 5 runs)
        runs = []
        races = 0
        for idx in range(1, repeat + 1):
            try:
                out = mcp_call(
                    base, token, "execute_luau",
                    {"dm": "server", "timeout": probe_timeout, "code": TEN_SEC_PROBE_LUAU},
                    timeout=http_wait,
                )
                fi = _extract_probe_fields(out)
                el = fi["value"].get("elapsed")
                run_ok = isinstance(el, (int, float)) and el >= 9.5 and fi["status"] == "done"
                if not run_ok:
                    races += 1
                runs.append({
                    "run": idx, "ok": run_ok, "status": fi["status"], "elapsed": el,
                    "peerId": fi["peerId"], "jobId": fi["jobId"], "auditSeq": fi["auditSeq"],
                })
            except _NET_ERRORS as exc:
                races += 1
                runs.append({"run": idx, "ok": False, "status": "error", "error": str(exc)})
        record(
            "B4-repeatability-5x",
            "pass" if races == 0 else "fail",
            f"{repeat - races}/{repeat} passed ({races} failure/race); "
            + ", ".join(f"#{r['run']}:{r['status']}(audit={r.get('auditSeq')})" for r in runs),
            {"runs": runs},
        )

        # B5: genuine probe_timeout failure case (with auditSeq check)
        try:
            to_res = mcp_call_raw(
                base, token, "execute_luau",
                {"dm": "server", "timeout": 3, "code": TIMEOUT_PROBE_LUAU},
                timeout=35,
            )
            ft = _extract_probe_fields(to_res.get("data"))
            raw_lower = json.dumps(to_res).lower()
            saw_timeout = to_res.get("isError") and ("probe_timeout" in raw_lower or "timeout" in raw_lower)
            has_audit = ft.get("auditSeq") is not None
            record(
                "B5-failure-truthfulness",
                "pass" if (saw_timeout and has_audit) else "fail",
                f"probe_timeout={saw_timeout} auditSeq={ft.get('auditSeq')} "
                f"(also run --check-no-peer without server peer + kill drill for peer_gone)",
                ft,
            )
        except _NET_ERRORS as exc:
            record("B5-failure-truthfulness", "fail", str(exc))

    # B6: edit-DM execution + ping regression
    edit_peers = [p for p in peer_rows if str(p.get("dm") or "").lower() == "edit"]
    if not edit_peers and not server_peers:
        record("B6-edit-dm-and-ping", "skipped", "no edit or server peer connected")
    else:
        try:
            ping_res = mcp_call(base, token, "bridge_ops", {"action": "status"}, timeout=20)
            edit_ok = True
            edit_detail = "edit=skipped(no edit peer)"
            if edit_peers:
                ed = mcp_call(
                    base, token, "execute_luau",
                    {"dm": "edit", "timeout": 30, "code": EDIT_DM_PROBE_LUAU},
                    timeout=45,
                )
                fe = _extract_probe_fields(ed)
                edit_ok = bool(fe["value"].get("ok"))
                edit_detail = f"edit_ok={edit_ok} isEdit={fe['value'].get('isEdit')} peer={fe['peerId']}"
            record(
                "B6-edit-dm-and-ping",
                "pass" if edit_ok else "fail",
                f"{edit_detail}; bridge_ops.status answered (version={ping_res.get('version') or (ping_res.get('health') or {}).get('version')})",
                {"editOk": edit_ok},
            )
        except _NET_ERRORS as exc:
            record("B6-edit-dm-and-ping", "fail", str(exc))

    # B7: bundled Luau 0.748 binaries
    b7 = check_bundled_luau(tools_dir=tools_dir)
    record("B7-bundled-luau-0.748", b7["status"], b7["detail"], b7["binaries"])
    return steps, False


def run_g7(args, base, token):
    steps = []
    record = _make_recorder(steps, token)

    # 1. The bridge answers and reports its version.
    try:
        health = http_json(base, "/api/health")
    except _NET_ERRORS as exc:
        record("bridge-reachable", "fail", f"{base} did not answer /api/health: {exc}")
        return steps, True
    record(
        "bridge-reachable",
        "pass",
        f"v{health.get('version')} · auth {health.get('authMode', 'unknown')} · "
        f"tools {health.get('mcp_tools')} · queued {health.get('queued')} · "
        f"peers {len(health.get('peers') or [])}",
        health,
    )

    # 2. Studio is connected through the plugin.
    try:
        peers = http_json(base, "/api/peers", token=token)
    except urllib.error.HTTPError as exc:
        record("studio-peer", "fail", f"/api/peers -> HTTP {exc.code} (token rejected?)")
        peers = {"peers": []}
    except _NET_ERRORS as exc:
        record("studio-peer", "fail", f"/api/peers -> {exc}")
        peers = {"peers": []}
    peer_rows = peers.get("peers") or []
    if peer_rows:
        def label(row):
            who = str(row.get("peerId") or row.get("peer") or row.get("id") or "?")
            dm = row.get("dm") or "?"
            plugin = row.get("pluginVersion")
            return f"{who}[{dm}]" + (f" plugin v{plugin}" if plugin else "")

        record("studio-peer", "pass", f"{len(peer_rows)} peer(s): " + ", ".join(label(row) for row in peer_rows[:4]), peers)
    else:
        record("studio-peer", "fail", "no Studio peer: open the place with the ArenaBridge plugin, then re-run")

    # 3. Tunnel state and public URL.
    try:
        tunnel = http_json(base, "/api/tunnel", token=token)
    except _NET_ERRORS as exc:
        tunnel = {"state": "error", "lastError": str(exc)}
    public_url = (tunnel.get("publicUrl") or "").rstrip("/")
    if tunnel.get("state") == "online" and public_url:
        record(
            "tunnel-online",
            "pass",
            f"{tunnel.get('flavor')} · {public_url} · health.ok={tunnel.get('health', {}).get('ok')}",
            tunnel,
        )
    else:
        record(
            "tunnel-online",
            "fail",
            f"state={tunnel.get('state')} url={public_url or 'none'} lastError={tunnel.get('lastError')}",
            tunnel,
        )

    # 4. The public URL serves the same bridge, with auth enforced.
    if public_url:
        try:
            with urllib.request.urlopen(public_url + "/api/health", timeout=15) as response:
                public_health = json.loads(response.read().decode("utf-8"))
            same = str(public_health.get("version")) == str(health.get("version"))
            record(
                "public-health",
                "pass" if same else "fail",
                f"public /api/health v{public_health.get('version')} "
                f"({'matches' if same else 'differs from local ' + str(health.get('version'))})",
                public_health,
            )
        except _NET_ERRORS as exc:
            record("public-health", "fail", f"public URL unreachable: {exc}")

    # 5. An MCP client reaches the bridge through the tunnel and talks to Studio.
    mcp_base = args.public_url.rstrip("/") if args.public_url else (public_url or base)
    try:
        status = mcp_call(mcp_base, token, "bridge_ops", {"action": "status"})
        inner = status.get("health") or status
        connected = bool(
            inner.get("studio_connected") or status.get("studio_connected") or status.get("studioConnected")
        )
        record("mcp-bridge-ops", "pass" if connected else "fail", f"studio_connected={connected} via {mcp_base}", status)
    except _NET_ERRORS as exc:
        record("mcp-bridge-ops", "fail", f"{mcp_base}/mcp: {exc}")

    # 6. A real Studio read through the tunnel (proves end-to-end, not just /api/health).
    if peer_rows:
        try:
            state = mcp_call(mcp_base, token, "get_studio_state", {})
            studio = state.get("studio") or {}
            place = studio.get("place") or state.get("place") or {}
            name = place.get("name") if isinstance(place, dict) else str(place)
            found = bool(name) or bool(state.get("studioConnected"))
            record(
                "mcp-studio-read",
                "pass" if found else "fail",
                f"place={name or 'unknown'} · dm={studio.get('dm')} · "
                f"isEdit={studio.get('isEdit')} · plugin v{studio.get('pluginVersion')}",
                {"place": name, "dm": studio.get("dm")},
            )
        except _NET_ERRORS as exc:
            record("mcp-studio-read", "fail", str(exc))

    # 7. Optional: the full bridge self-test, including the Studio smoke test.
    if args.self_test:
        try:
            result = mcp_call(mcp_base, token, "self_test", {"includeStudioSmoke": True}, timeout=600)
            ok = bool(result.get("ok"))
            record("self-test", "pass" if ok else "fail", f"ok={ok} tools={len(result.get('toolMatrix') or [])}", {"ok": ok})
        except _NET_ERRORS as exc:
            record("self-test", "fail", str(exc))
    else:
        record("self-test", "skipped", "pass --self-test to run every tool through the tunnel")

    # 7b. Confirmation gate posture, live subscriptions, and playtest capabilities.
    gate = health.get("confirmGate") or {}
    if gate.get("mode") and gate["mode"] != "off":
        record(
            "confirmation-gate",
            "pass",
            f"mode {gate['mode']} · pending {gate.get('pendingCount')} · "
            f"ttl {gate.get('ttlSeconds')}s · counters {gate.get('counters')}",
            gate,
        )
    else:
        record(
            "confirmation-gate",
            "skipped",
            "gate is off (start the bridge with --require-confirm write to lock writes behind a human)",
        )

    try:
        subs = http_json(base, "/api/subscriptions", token=token)
        record("subscriptions-endpoint", "pass", f"{subs.get('count')} live subscription(s)", subs)
    except _NET_ERRORS as exc:
        record("subscriptions-endpoint", "fail", f"/api/subscriptions -> {exc}")

    if not peer_rows:
        record("playtest-surface", "skipped", "no Studio peer to probe")
    else:
        try:
            caps = mcp_call(mcp_base, token, "playtest_capabilities", {})
            services = {
                key: bool((caps.get(key) or {}).get("available"))
                for key in ("virtualInput", "deviceSimulator", "studioTestService", "multiplayerTest")
            }
            running = bool((caps.get("playtest") or {}).get("running"))
            detail = (
                f"studio {caps.get('studioVersion')} · "
                + " ".join(f"{k}={'yes' if v else 'no'}" for k, v in services.items())
                + f" · playtest {'running' if running else 'idle'}"
            )
            unsupported = [k for k, v in services.items() if not v]
            record(
                "playtest-surface",
                "pass" if not unsupported else "skipped",
                detail if not unsupported else detail + " · below baseline: " + ", ".join(unsupported),
                caps,
            )
            if services["deviceSimulator"]:
                status = mcp_call(mcp_base, token, "manage_device_simulator", {"action": "status"})
                current = status.get("current") or {}
                record(
                    "device-simulator-read",
                    "pass" if current else "fail",
                    f"device {current.get('deviceId')} · {current.get('orientation')} · "
                    f"{current.get('resolution')} @ {current.get('pixelDensity')} dpi",
                    status,
                )
            if services["virtualInput"] and running:
                receipt = mcp_call(mcp_base, token, "simulate_input", {"steps": [{"action": "move", "position": [12, 12]}]})
                ok = bool(receipt.get("delivered"))
                record(
                    "virtual-input",
                    "pass" if ok else "fail",
                    f"delivered {receipt.get('delivered')}/{receipt.get('total', 1)} via {receipt.get('steps')}",
                    receipt,
                )
            else:
                record(
                    "virtual-input",
                    "skipped",
                    "needs VirtualInput and a running playtest; the bridge refuses to fake a delivery",
                )
        except _NET_ERRORS as exc:
            record("playtest-surface", "fail", str(exc))

    # 8. Audit chain stays intact after all of that traffic.
    try:
        audit = http_json(base, "/api/audit?verify=1", token=token)
        record(
            "audit-verify",
            "pass" if audit.get("ok") else "fail",
            f"chain {'intact' if audit.get('ok') else 'BROKEN'} · {audit.get('checked')} entries",
            audit,
        )
    except _NET_ERRORS as exc:
        record("audit-verify", "fail", str(exc))

    return steps, False


def build_evidence(kind, base, steps, started, *, fatal=False, token=""):
    passed = sum(1 for s in steps if s["status"] == "pass")
    failed = sum(1 for s in steps if s["status"] == "fail")
    skipped = sum(1 for s in steps if s["status"] == "skipped")
    verdict = "pass" if failed == 0 and passed else ("blocked" if fatal else ("incomplete" if failed == 0 else "fail"))
    return sanitize_obj(
        {
            "kind": kind,
            "generated": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "url": base,
            "verdict": verdict,
            "counts": {"pass": passed, "fail": failed, "skipped": skipped},
            "durationSec": round(time.time() - started, 2),
            "steps": steps,
        },
        token,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", default="http://127.0.0.1:8077", help="Bridge base URL (local or tunnel)")
    parser.add_argument("--token", default=os.environ.get("BRIDGE_TOKEN", ""), help="Bridge token")
    parser.add_argument("--v7-gate", action="store_true", help="Run V7 checklist §1 (B1–B7) against live Studio")
    parser.add_argument("--v7-plan", action="store_true", help="Offline preview of B1–B7 plus local B7 Luau binary check")
    parser.add_argument("--repeat", type=int, default=5, help="Repeatability count for B4 (default 5, max 20)")
    parser.add_argument("--probe-timeout", type=int, default=60, help="Server-DM probe timeout in seconds (30–120)")
    parser.add_argument("--check-no-peer", action="store_true", help="With --v7-gate: verify truthful no_peer error")
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Also run the bridge self-test through /mcp in G7 mode (slow; touches every tool)",
    )
    parser.add_argument(
        "--public-url",
        default=None,
        help="Also verify the public URL reported by /api/tunnel (default: the tunnel's own URL)",
    )
    parser.add_argument("--json-out", default=None, help="Write sanitized evidence JSON here")
    parser.add_argument("--markdown-out", default=None, help="Write sanitized Markdown table here")
    args = parser.parse_args(argv)

    base = args.url.rstrip("/")
    token = args.token
    started = time.time()

    if args.v7_plan:
        print(f"Arena bridge V7 release-gate plan (offline) · {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
        steps = run_v7_plan()
        kind, fatal = "v7-gate-plan", False
        target_label = "offline"
    elif args.v7_gate:
        print(f"Arena bridge V7 release gate (B1–B7) · {base} · {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
        steps, fatal = run_v7_gate(
            base,
            token,
            repeat=args.repeat,
            probe_timeout=args.probe_timeout,
            check_no_peer=args.check_no_peer,
        )
        kind = "v7-release-gate"
        target_label = base
    else:
        print(f"Arena bridge live acceptance · {base} · {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
        steps, fatal = run_g7(args, base, token)
        kind = "live-acceptance"
        target_label = base

    evidence = build_evidence(kind, target_label, steps, started, fatal=fatal, token=token)
    c = evidence["counts"]
    print(f"\nverdict: {evidence['verdict']} ({c['pass']} pass / {c['fail']} fail / {c['skipped']} skip)")

    if args.json_out:
        path = os.path.abspath(args.json_out)
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(evidence, handle, indent=2)
        print(f"[written] {path}", file=sys.stderr)
    if args.markdown_out:
        path = os.path.abspath(args.markdown_out)
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(render_markdown(evidence))
        print(f"[written] {path}", file=sys.stderr)
    if not args.json_out and not args.markdown_out and not args.v7_plan:
        print("\nPaste into docs/OPS.md or roblox-bridge/docs/V7_STATUS.md:\n")
        print(render_markdown(evidence) if args.v7_gate else json.dumps(evidence, indent=2))

    if args.v7_plan:
        return 0
    return 0 if evidence["verdict"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
