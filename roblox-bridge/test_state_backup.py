import json
import tempfile
import unittest
from pathlib import Path

import state_backup


class TestStateBackup(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state = self.root / "bus.json"
        self.backup = self.root / "backup.json"
        self.state.write_text(json.dumps({"version":"6.5.0","seq":8,"agents":[{"id":"a","name":"Build"}],
             "tasks":[{"id":"t1","title":"Safe"}],"directChat":[{"text":"bearer abc123"}],
             "tokens":{"owner":"should-not-copy"}}), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_export_redacts_credentials_and_import_defaults_to_dry_run(self):
        out = state_backup.create_backup(self.state, self.backup)
        doc = json.loads(self.backup.read_text())
        self.assertFalse(out["includesCredentials"])
        self.assertNotIn("tokens", doc["state"])
        self.assertIn("[redacted]", doc["state"]["directChat"][0]["text"])
        dry = state_backup.restore_backup(self.backup, self.root / "restore.json")
        self.assertTrue(dry["dryRun"])
        self.assertFalse((self.root / "restore.json").exists())

    def test_restore_is_atomic_and_preserves_bus_shape_without_credentials(self):
        state_backup.create_backup(self.state, self.backup)
        target = self.root / "restore.json"
        original = b'{"version":"old","seq":2,"tasks":[]}'
        target.write_bytes(original)
        result = state_backup.restore_backup(self.backup, target, dry_run=False)
        self.assertTrue(result["ok"])
        self.assertEqual(Path(result["rollbackPath"]).read_bytes(), original)
        self.assertEqual(Path(result["rollbackPath"]).stat().st_mode & 0o777, 0o600)
        restored = json.loads(target.read_text())
        self.assertEqual(restored["tasks"][0]["id"], "t1")
        self.assertNotIn("tokens", restored)

    def test_rollback_dry_run_and_apply_restore_previous_state_and_keep_redo(self):
        state_backup.create_backup(self.state, self.backup)
        target = self.root / "restore.json"
        previous = {"version": "6.5.0", "seq": 4, "agents": [], "tasks": []}
        target.write_text(json.dumps(previous), encoding="utf-8")
        state_backup.restore_backup(self.backup, target, dry_run=False)
        dry = state_backup.rollback_restore(target)
        self.assertTrue(dry["dryRun"])
        self.assertNotEqual(json.loads(target.read_text()), previous)
        result = state_backup.rollback_restore(target, apply=True)
        self.assertEqual(json.loads(target.read_text()), previous)
        self.assertTrue(Path(result["redoPath"]).exists())
        self.assertFalse(Path(str(target) + ".pre-restore").exists())

    def test_restore_refuses_to_clobber_existing_rollback(self):
        state_backup.create_backup(self.state, self.backup)
        target = self.root / "restore.json"
        target.write_text('{"old":true}', encoding="utf-8")
        rollback = target.with_name(target.name + ".pre-restore")
        rollback.write_text("operator data", encoding="utf-8")
        with self.assertRaises(FileExistsError):
            state_backup.restore_backup(self.backup, target, dry_run=False)
        self.assertEqual(target.read_text(encoding="utf-8"), '{"old":true}')
        self.assertEqual(rollback.read_text(encoding="utf-8"), "operator data")

    def test_corrupt_incompatible_partial_and_oversized_rejected(self):
        self.backup.write_text("not json")
        with self.assertRaises(ValueError):
            state_backup.inspect_backup(self.backup)
        self.backup.write_text(json.dumps({"format":state_backup.FORMAT,"formatVersion":99,"state":{}}))
        with self.assertRaises(ValueError):
            state_backup.inspect_backup(self.backup)
        self.backup.write_text(json.dumps({"format":state_backup.FORMAT,"formatVersion":1,"includesCredentials":False,
                                           "state":{"tasks":"not-a-list"}}))
        with self.assertRaises(ValueError):
            state_backup.inspect_backup(self.backup)
        self.backup.write_bytes(b" " * (state_backup.MAX_BYTES + 1))
        with self.assertRaises(ValueError):
            state_backup.inspect_backup(self.backup)

    def test_checksum_verification_legacy_compat_and_tamper_detection(self):
        out = state_backup.create_backup(self.state, self.backup)
        self.assertIn("stateSha256", out)
        summary = state_backup.verify_backup(self.backup)
        self.assertTrue(summary["ok"])
        self.assertTrue(summary["checksumVerified"])
        self.assertEqual(summary["counts"]["tasks"], 1)
        # Tampering with state invalidates stateSha256.
        doc = json.loads(self.backup.read_text(encoding="utf-8"))
        doc["state"]["seq"] = 999
        self.backup.write_text(json.dumps(doc), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "stateSha256"):
            state_backup.inspect_backup(self.backup)
        # Legacy v1 backup without stateSha256 remains readable and flags checksumVerified=False.
        del doc["stateSha256"]
        self.backup.write_text(json.dumps(doc), encoding="utf-8")
        legacy = state_backup.verify_backup(self.backup)
        self.assertTrue(legacy["ok"])
        self.assertFalse(legacy["checksumVerified"])

    def test_rejects_symlinks_and_non_dict_counters(self):
        link = self.root / "link-backup.json"
        state_backup.create_backup(self.state, self.backup)
        link.symlink_to(self.backup)
        with self.assertRaisesRegex(ValueError, "symlink"):
            state_backup.inspect_backup(link)
        target_link = self.root / "target-link.json"
        target_link.symlink_to(self.state)
        with self.assertRaisesRegex(ValueError, "symlink"):
            state_backup.restore_backup(self.backup, target_link, dry_run=False)
        bad = self.root / "bad-counters.json"
        bad.write_text(json.dumps({
            "format": state_backup.FORMAT, "formatVersion": 1,
            "includesCredentials": False, "state": {"counters": ["nope"]},
        }), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "counters"):
            state_backup.inspect_backup(bad)


class TestV7ReleasePackagingAndGate(unittest.TestCase):
    def test_release_archive_includes_dashboard_facility_and_verifies_manifest(self):
        import importlib.util
        import zipfile

        repo_root = Path(__file__).resolve().parent.parent
        if not (repo_root / ".git").exists():
            self.skipTest("build_release requires a Git checkout")
        spec = importlib.util.spec_from_file_location(
            "build_release", repo_root / "roblox-bridge" / "tools" / "build_release.py"
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        selected = {rel for rel, _ in mod.selected_files()}
        for required in (
            "roblox-bridge/static/index.html",
            "roblox-bridge/static/dashboard.css",
            "roblox-bridge/static/dashboard.js",
            "roblox-bridge/static/workflow_canvas.js",
            "roblox-bridge/static/facility.js",
            "roblox-bridge/ArenaBridge.lua",
            "roblox-bridge/poses.json",
            "roblox-bridge/tools/install_luau_linux.sh",
            "roblox-bridge/tools/check_globals.sh",
            "roblox-bridge/tools/dashboard_harness.js",
            "docs/RELEASE_CHECKLIST.md",
            "docs/FACTS.md",
            "Makefile",
            "pyproject.toml",
            "tools/check_lint.sh",
            "tools/lint_ble_baseline.txt",
            "jobs/live_acceptance.py",
        ):
            self.assertIn(required, selected, f"missing from release archive selection: {required}")
        for forbidden in ("roblox-bridge/bridge.token", "roblox-bridge/tokens.json", ".mcp.json"):
            self.assertNotIn(forbidden, selected)

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "test-release.zip"
            mod.build(out)
            res = mod.verify(out)
            self.assertTrue(res["ok"])
            self.assertTrue(res["sidecarChecked"])
            # Tampering with an archive entry breaks manifest verification.
            tampered = Path(tmp) / "tampered.zip"
            with zipfile.ZipFile(out, "r") as zin, zipfile.ZipFile(tampered, "w") as zout:
                for item in zin.infolist():
                    data = zin.read(item.filename)
                    if item.filename.endswith("START_HERE.md"):
                        data += b"\ntampered"
                    zout.writestr(item, data)
            with self.assertRaisesRegex(ValueError, "Checksum mismatch"):
                mod.verify(tampered)

    def test_v7_gate_runner_plan_luau_check_stub_live_and_redaction(self):
        import hashlib
        from http.server import BaseHTTPRequestHandler, HTTPServer
        import importlib.util
        import os
        import threading

        repo_root = Path(__file__).resolve().parent.parent
        spec = importlib.util.spec_from_file_location(
            "live_acceptance", repo_root / "jobs" / "live_acceptance.py"
        )
        la = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(la)

        # Offline plan must never claim live PASSes (B1/B2 stay skipped). B7 is
        # the local bundled-Luau check: the plan must agree with the checker
        # whatever the tree ships — "fail" while unverified, "pass" once the
        # stamped 0.748 binaries are bundled (they are, since the B7 install).
        plan = la.run_v7_plan(quiet=True)
        by_step = {s["step"]: s["status"] for s in plan}
        self.assertEqual(by_step["B1-server-peer-ready"], "skipped")
        self.assertEqual(by_step["B2-server-probe-10s"], "skipped")
        expected_b7 = "pass" if la.check_bundled_luau()["ok"] else "fail"
        self.assertEqual(by_step["B7-bundled-luau-0.748"], expected_b7)

        # Valid 0.748 stamp passes only when executable hashes match and differ from pre-0.748.
        with tempfile.TemporaryDirectory() as tdir:
            td = Path(tdir)
            for name, payload in (("luau-compile", b"luau0748-c"), ("luau-analyze", b"luau0748-a")):
                p = td / name
                p.write_bytes(payload)
                os.chmod(p, 0o755)
            c_sha = hashlib.sha256(b"luau0748-c").hexdigest()
            a_sha = hashlib.sha256(b"luau0748-a").hexdigest()
            (td / "luau-version.txt").write_text(
                f"version=0.748\nluau-compile={c_sha}\nluau-analyze={a_sha}\n", encoding="utf-8"
            )
            self.assertTrue(la.check_bundled_luau(tools_dir=td)["ok"])
            (td / "luau-compile").write_bytes(b"corrupted")
            self.assertFalse(la.check_bundled_luau(tools_dir=td)["ok"])

            # Restore for stub server B1–B7 run with secret redaction check.
            (td / "luau-compile").write_bytes(b"luau0748-c")
            secret = "SUPER_SECRET_OPERATOR_TOKEN_XYZ"
            seq = [100]

            class Stub(BaseHTTPRequestHandler):
                def log_message(self, *_args):
                    return

                def _send(self, obj, code=200):
                    raw = json.dumps(obj).encode("utf-8")
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_GET(self):
                    if self.path == "/api/health":
                        self._send({"version": "7.0.0", "mcp_tools": 110, "authMode": "token"})
                    elif self.path == "/api/peers":
                        self._send({"peers": [
                            {"peerId": "srv-1", "dm": "server", "online": True, "busy": False},
                            {"peerId": "ed-1", "dm": "edit", "online": True, "busy": False},
                        ]})
                    else:
                        self._send({}, 404)

                def do_POST(self):
                    length = int(self.headers.get("Content-Length", "0"))
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                    params = body.get("params") or {}
                    tool = params.get("name")
                    args = params.get("arguments") or {}
                    seq[0] += 1
                    if tool == "bridge_ops":
                        payload = {"version": "7.0.0", "ok": True, "note": f"Bearer {secret}"}
                        self._send({"result": {"isError": False, "content": [{"text": json.dumps(payload)}]}})
                    elif tool == "execute_luau" and args.get("timeout") == 3:
                        payload = {"ok": False, "code": "probe_timeout", "auditSeq": seq[0], "error": f"timeout {secret}"}
                        self._send({"result": {"isError": True, "content": [{"text": json.dumps(payload)}]}})
                    elif tool == "execute_luau" and args.get("dm") == "edit":
                        payload = {"ok": True, "status": "done", "peerId": "ed-1", "result": {"ok": True, "isEdit": True}}
                        self._send({"result": {"isError": False, "content": [{"text": json.dumps(payload)}]}})
                    elif "CharacterRemoving" in (args.get("code") or ""):
                        payload = {"ok": True, "status": "done", "peerId": "srv-1", "auditSeq": seq[0],
                                   "result": {"removed": True, "respawned": True, "elapsed": 2.4}}
                        self._send({"result": {"isError": False, "content": [{"text": json.dumps(payload)}]}})
                    elif "serverDelta" in (args.get("code") or ""):
                        payload = {"ok": True, "status": "done", "peerId": "srv-1", "auditSeq": seq[0],
                                   "result": {"elapsed": 2.0, "serverDelta": 2.0}}
                        self._send({"result": {"isError": False, "content": [{"text": json.dumps(payload)}]}})
                    else:
                        payload = {"ok": True, "status": "done", "peerId": "srv-1", "jobId": f"j-{seq[0]}",
                                   "auditSeq": seq[0], "result": {"elapsed": 10.02}}
                        self._send({"result": {"isError": False, "content": [{"text": json.dumps(payload)}]}})

            srv = HTTPServer(("127.0.0.1", 0), Stub)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                base = f"http://127.0.0.1:{srv.server_address[1]}"
                steps, fatal = la.run_v7_gate(base, secret, repeat=3, probe_timeout=60, tools_dir=td, quiet=True)
                self.assertFalse(fatal)
                ev = la.build_evidence("v7-release-gate", base, steps, 0.0, token=secret)
                self.assertEqual(ev["verdict"], "pass")
                md = la.render_markdown(ev)
                self.assertNotIn(secret, json.dumps(ev))
                self.assertNotIn(secret, md)
                self.assertIn("B4-repeatability-5x", md)
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
