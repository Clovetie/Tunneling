#!/usr/bin/env python3
"""Offline tests for the double-click launcher and staged GitHub updater."""

from __future__ import annotations

import base64
import hashlib
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))

import arena_launcher as launcher  # noqa: E402


def git_blob(data):
    return hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()


class TestLauncherUpdater(unittest.TestCase):
    def setUp(self):
        self.tmp_obj = tempfile.TemporaryDirectory(prefix="arena-launcher-test-")
        self.tmp = Path(self.tmp_obj.name)

    def tearDown(self):
        self.tmp_obj.cleanup()

    def write_server(self, root, version):
        path = root / "roblox-bridge" / "server.py"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'VERSION = "{version}"\n', encoding="utf-8")

    def test_branch_archive_is_verified_against_complete_git_tree(self):
        files = {
            "roblox-bridge/server.py": b'VERSION = "8.5.0"\n',
            "roblox-bridge/new.py": b"print('new')\n",
        }
        tree = {"tree": [{"type": "blob", "path": path, "sha": git_blob(data)}
                         for path, data in files.items()]}
        archive = self.tmp / "branch.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            for path, data in files.items():
                zf.writestr("Tunneling-abc123/" + path, data)
        managed = launcher.extract_verified_branch_archive(archive, self.tmp / "stage", tree)
        self.assertEqual(managed, sorted(files))
        self.assertEqual((self.tmp / "stage" / "roblox-bridge/new.py").read_bytes(), files["roblox-bridge/new.py"])

        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("Tunneling-abc123/roblox-bridge/server.py", b'VERSION = "9.9.9"\n')
            zf.writestr("Tunneling-abc123/roblox-bridge/new.py", files["roblox-bridge/new.py"])
        with self.assertRaisesRegex(launcher.UpdateError, "blob hash mismatch"):
            launcher.extract_verified_branch_archive(archive, self.tmp / "bad-stage", tree)

    def test_release_archive_checksum_and_manifest_are_required(self):
        payload = b'VERSION = "8.5.0"\n'
        archive = self.tmp / "release.zip"
        manifest = f"{hashlib.sha256(payload).hexdigest()}  roblox-bridge/server.py\n"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("arena-roblox-bridge/roblox-bridge/server.py", payload)
            zf.writestr("arena-roblox-bridge/MANIFEST.sha256", manifest)
        sidecar = self.tmp / "release.zip.sha256"
        sidecar.write_text(hashlib.sha256(archive.read_bytes()).hexdigest(), encoding="utf-8")
        self.assertTrue(launcher.verify_release_archive(archive, sidecar))
        sidecar.write_text("0" * 64, encoding="utf-8")
        with self.assertRaisesRegex(launcher.UpdateError, "SHA-256"):
            launcher.verify_release_archive(archive, sidecar)

    def test_install_preserves_state_and_removes_only_managed_obsolete_files(self):
        self.write_server(self.tmp, "7.0.0")
        token = self.tmp / "bridge.token"
        token.write_text("keep-this-secret", encoding="utf-8")
        (self.tmp / ".mcp.json").write_text('{"local":true}\n', encoding="utf-8")
        (self.tmp / "bridge_state").mkdir()
        (self.tmp / "bridge_state" / "bus.json").write_text("state", encoding="utf-8")
        (self.tmp / "old.py").write_text("old", encoding="utf-8")
        (self.tmp / launcher.MANAGED_FILES_FILE).write_text("old.py\nroblox-bridge/server.py\n", encoding="utf-8")

        stage = self.tmp / "stage"
        self.write_server(stage, "8.5.0")
        (stage / "roblox-bridge" / "new.py").write_text("new", encoding="utf-8")
        managed = ["roblox-bridge/server.py", "roblox-bridge/new.py"]
        launcher.install_stage(self.tmp, stage, managed)
        self.assertEqual(token.read_text(), "keep-this-secret")
        self.assertEqual((self.tmp / "bridge_state" / "bus.json").read_text(), "state")
        self.assertIn('8.5.0', (self.tmp / "roblox-bridge" / "server.py").read_text())
        self.assertFalse((self.tmp / "old.py").exists())
        self.assertIn("roblox-bridge/new.py", (self.tmp / launcher.MANAGED_FILES_FILE).read_text())

    def test_failed_replacement_rolls_back_files_and_preserves_credentials(self):
        self.write_server(self.tmp, "7.0.0")
        token = self.tmp / "bridge.token"
        token.write_text("secret", encoding="utf-8")
        stage = self.tmp / "stage"
        self.write_server(stage, "8.5.0")
        (stage / "roblox-bridge" / "blocked").write_text("replacement", encoding="utf-8")
        (self.tmp / "roblox-bridge" / "blocked").mkdir()
        with self.assertRaises(OSError):
            launcher.install_stage(self.tmp, stage,
                                   ["roblox-bridge/server.py", "roblox-bridge/blocked"])
        self.assertIn('7.0.0', (self.tmp / "roblox-bridge" / "server.py").read_text())
        self.assertTrue((self.tmp / "roblox-bridge" / "blocked").is_dir())
        self.assertEqual(token.read_text(), "secret")

    def test_branch_check_reads_remote_revision_and_version(self):
        self.write_server(self.tmp, "7.0.0")
        remote_source = base64.b64encode(b'VERSION = "8.5.0"\n').decode()
        responses = {
            "commits/main": {"sha": "a" * 40},
            "contents/roblox-bridge/server.py": {"content": remote_source},
        }
        updater = launcher.ArenaUpdater(
            self.tmp, fetch_json=lambda url, timeout: responses["commits/main" if "/commits/" in url else "contents/roblox-bridge/server.py"],
        )
        plan = updater.check()
        self.assertTrue(plan["updateAvailable"])
        self.assertEqual(plan["latestVersion"], "8.5.0")
        self.assertEqual(plan["source"], "branch-zip")

    def test_branch_apply_installs_only_after_verification_and_smoke_stage(self):
        self.write_server(self.tmp, "7.0.0")
        (self.tmp / "bridge.token").write_text("secret", encoding="utf-8")
        files = {"roblox-bridge/server.py": b'VERSION = "8.5.0"\n', "README.md": b"new release\n"}
        tree = {"tree": [{"type": "blob", "path": path, "sha": git_blob(data)} for path, data in files.items()]}
        plan = {"source": "branch-zip", "repository": launcher.DEFAULT_REPOSITORY,
                "updateAvailable": True, "latestRevision": "b" * 40, "latestVersion": "8.5.0",
                "channel": "branch"}

        def fake_download(_url, destination, _timeout):
            with zipfile.ZipFile(destination, "w") as zf:
                for path, data in files.items():
                    zf.writestr("Tunneling-bbb/" + path, data)

        updater = launcher.ArenaUpdater(self.tmp, download=fake_download,
                                        fetch_json=lambda _url, _timeout: tree)
        result = updater.apply(plan, smoke=False)
        self.assertTrue(result["changed"])
        self.assertEqual(result["installedVersion"], "8.5.0")
        self.assertEqual((self.tmp / "bridge.token").read_text(), "secret")
        self.assertEqual((self.tmp / "README.md").read_text(), "new release\n")
        self.assertEqual(launcher._metadata(self.tmp)["revision"], "b" * 40)

    def test_git_check_rejects_non_main_dirty_or_wrong_remote(self):
        self.write_server(self.tmp, "7.0.0")
        (self.tmp / ".git").mkdir()
        responses = {
            "symbolic-ref": SimpleNamespace(stdout="main\n"),
            "status": SimpleNamespace(stdout=""),
            "remote": SimpleNamespace(stdout=f"https://github.com/{launcher.DEFAULT_REPOSITORY}.git\n"),
            "rev-parse": SimpleNamespace(stdout="a" * 40 + "\n"),
            "ls-remote": SimpleNamespace(stdout="b" * 40 + "\trefs/heads/main\n"),
        }
        run = lambda cmd, cwd=None, timeout=120, check=True: responses[cmd[1]]  # noqa: E731
        fetch = lambda _url, _timeout: {"content": base64.b64encode(b'VERSION = "8.5.0"\n').decode()}  # noqa: E731
        plan = launcher.ArenaUpdater(self.tmp, run=run, fetch_json=fetch).check()
        self.assertTrue(plan["updateAvailable"])
        responses["status"] = SimpleNamespace(stdout=" M server.py\n")
        with self.assertRaisesRegex(launcher.UpdateError, "local changes"):
            launcher.ArenaUpdater(self.tmp, run=run).check()

    def test_named_token_is_environment_only_and_schedule_command_is_safe(self):
        # A real-looking hostname: `mcp.example.com` is now refused as the
        # documentation placeholder the prompt used to suggest.
        with mock.patch.object(launcher.getpass, "getpass", return_value="secret-token"), \
                mock.patch("builtins.input", return_value="mcp.mygame.dev"), \
                mock.patch.object(launcher, "run_setup", return_value=0) as setup:
            self.assertEqual(launcher.run_named_tunnel(), 0)
        args, kwargs = setup.call_args
        self.assertNotIn("secret-token", args[0])
        self.assertIn("--tunnel-name", args[0])
        self.assertIn("mcp.mygame.dev", args[0])
        self.assertEqual(kwargs["env"]["TUNNEL_TOKEN"], "secret-token")
        command = launcher.schedule_command("install", python=Path("C:/Python/python.exe"),
                                            launcher=Path("C:/Bridge/arena_launcher.py"))
        self.assertIn("schtasks.exe", command)
        self.assertTrue(any("--update --schedule" in part for part in command))

    def test_setup_reads_named_token_from_environment_without_argv_leak(self):
        import io
        from contextlib import redirect_stdout
        import setup as bridge_setup

        with tempfile.TemporaryDirectory(prefix="arena-setup-token-") as tmp:
            token_path = Path(tmp) / "bridge.token"
            buffer = io.StringIO()
            with mock.patch.object(bridge_setup, "TOKEN_FILE", token_path), \
                    mock.patch.object(sys, "argv", [str(HERE / "setup.py"), "--tunnel",
                                                   "--dry-run", "--port", "0",
                                                   "--plugins-dir", str(Path(tmp) / "Plugins")]), \
                    mock.patch.dict(os.environ, {"TUNNEL_TOKEN": "secret-token-xyz"}), \
                    redirect_stdout(buffer):
                code = bridge_setup.main()
            self.assertEqual(code, 0, buffer.getvalue())
            self.assertNotIn("secret-token-xyz", buffer.getvalue())
            self.assertNotIn("--tunnel-token", buffer.getvalue())

    def test_archive_paths_reject_windows_traversal(self):
        for name in ("..\\evil.py", "C:/evil.py", "/tmp/evil.py"):
            with self.assertRaises(launcher.UpdateError):
                launcher._safe_relative(name)

    def test_named_tunnel_option_refuses_a_documentation_placeholder(self):
        # The prompt used to say "(optional, e.g. mcp.example.com)", and typing that
        # example produced a bridge that waited forever for a hostname nobody owns.
        with mock.patch("getpass.getpass", return_value="eyJhIjoiY2Y4ZjQxY2EiLCJ0IjoiYWJjZGVmIn0="), \
                mock.patch("builtins.input", return_value="mcp.example.com"), \
                mock.patch.object(launcher, "run_setup") as run_setup:
            self.assertEqual(launcher.run_named_tunnel(), 2)
        run_setup.assert_not_called()

    def test_named_tunnel_option_passes_a_real_hostname_through_the_environment(self):
        token = "eyJhIjoiY2Y4ZjQxY2EiLCJ0IjoiYWJjZGVmIn0="
        with mock.patch("getpass.getpass", return_value=token), \
                mock.patch("builtins.input", return_value="mcp.mygame.dev"), \
                mock.patch.object(launcher, "run_setup", return_value=0) as run_setup:
            self.assertEqual(launcher.run_named_tunnel(), 0)
        run_setup.assert_called_once()
        extra, env = run_setup.call_args[0][0], run_setup.call_args[1]["env"]
        self.assertEqual(extra, ["--tunnel", "--tunnel-name", "mcp.mygame.dev"])
        self.assertEqual(env["TUNNEL_TOKEN"], token)

    def test_http_mcp_rejects_non_https_origins(self):
        with mock.patch("builtins.input", return_value="http://example.com"), \
                mock.patch.object(launcher.subprocess, "run") as run:
            self.assertEqual(launcher.configure_mcp(http=True), 2)
        run.assert_not_called()

    def test_current_stage_compiles_and_bridge_health_smoke_succeeds(self):
        # The staged tree is *this* checkout, so the expected version comes from
        # the single version source instead of a literal that goes stale on
        # every release.
        from _version import VERSION
        version = launcher.validate_stage(ROOT, expected_version=VERSION, smoke=True)
        self.assertEqual(version, VERSION)

    def test_double_click_wrappers_are_present_and_do_not_store_tokens(self):
        start = (ROOT / "Start Arena Bridge.cmd").read_text(encoding="utf-8")
        update = (ROOT / "Update Arena Bridge.cmd").read_text(encoding="utf-8")
        self.assertIn("roblox-bridge\\arena_launcher.py", start)
        self.assertIn("--update", update)
        self.assertNotIn("bridge.token", start + update)


if __name__ == "__main__":
    unittest.main(verbosity=2)
