#!/usr/bin/env python3
"""Tests for the two no-PC paths: `sandbox_up.py` and `gh_relay.py`.

Kept out of `test_bridge_mcp.py` on purpose — that suite asserts a tool count
(253) that `tools/emit_facts.py` publishes in the docs, so appending tests there
would rewrite a documented number. `make test` runs both files.

Everything here is offline: the sandbox binds an ephemeral loopback port, the
relay talks to a bare repository under `tempfile`, and no test needs a Studio
install, a tunnel or network egress.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
SANDBOX = HERE / "sandbox_up.py"
RELAY = HERE / "gh_relay.py"


def _run(cmd, cwd=HERE, env=None, timeout=120):
    return subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True,
                          timeout=timeout, env={**os.environ, **(env or {})})


def _git(args, cwd):
    out = _run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args], cwd=cwd)
    if out.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {out.stderr}")
    return out.stdout


class TestSandboxLauncher(unittest.TestCase):
    """One session for the class: start it once, assert everything, stop it last."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="arena-sandbox-")
        cls.state = Path(cls.tmp.name) / "state"
        out = _run([sys.executable, "-B", str(SANDBOX), "--state-dir", str(cls.state),
                    "up", "--port", "0", "--peers", "2", "--detach", "--json"])
        if out.returncode != 0:
            cls.tmp.cleanup()
            raise AssertionError(f"sandbox did not start: {out.stdout}\n{out.stderr}")
        cls.session = json.loads(out.stdout)
        cls.token = Path(cls.session["tokenFile"]).read_text(encoding="utf-8").strip()

    @classmethod
    def tearDownClass(cls):
        _run([sys.executable, "-B", str(SANDBOX), "--state-dir", str(cls.state), "down"])
        cls.tmp.cleanup()

    def _request(self, path, payload=None):
        url = self.session["url"] + path
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(url, data=data, method="POST" if data else "GET")
        req.add_header("X-Arena-Token", self.token)
        if data:
            req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode())

    def test_01_health_and_peers(self):
        health = self._request("/api/health")
        self.assertTrue(health["ok"])
        self.assertTrue(health["studio_connected"])
        state = self._request("/api/state")
        self.assertEqual(sorted(p["peerId"] for p in state["peers"]),
                         ["edit-sandbox01", "edit-sandbox02"])

    def test_02_token_is_private(self):
        path = Path(self.session["tokenFile"])
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertGreaterEqual(len(self.token), 32)
        self.assertNotIn(self.token, json.dumps(self.session))
        self.assertFalse((HERE / "bridge.token").exists(),
                         "the launcher must not create a repo-local bridge.token")

    def test_03_job_roundtrip(self):
        job = self._request("/api/jobs", {"type": "run_luau",
                                          "payload": {"code": "return game.Name"},
                                          "wait": 20})
        self.assertEqual(job["status"], "done")
        self.assertTrue(job["ok"])
        self.assertIn(job["claimedBy"], ("edit-sandbox01", "edit-sandbox02"))

    def test_04_status_and_env(self):
        status = _run([sys.executable, "-B", str(SANDBOX), "--state-dir", str(self.state), "status"])
        self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
        self.assertIn("connected", status.stdout)
        env = json.loads(_run([sys.executable, "-B", str(SANDBOX), "--state-dir", str(self.state),
                               "env", "--json"]).stdout)
        self.assertEqual(env["BRIDGE_URL"], self.session["url"])
        self.assertEqual(env["BRIDGE_TOKEN"], self.token)

    def test_05_mcp_config_targets_the_sandbox(self):
        cfg = json.loads(_run([sys.executable, "-B", str(SANDBOX), "--state-dir", str(self.state),
                               "config"]).stdout)
        http = cfg["http"]["mcpServers"]["roblox-sandbox"]
        self.assertEqual(http["url"], self.session["mcp"])
        self.assertEqual(http["headers"]["Authorization"], f"Bearer {self.token}")

    def test_06_exposed_bind_needs_the_flag(self):
        out = _run([sys.executable, "-B", str(SANDBOX), "--state-dir", str(self.state),
                    "up", "--host", "0.0.0.0", "--port", "0"])
        self.assertEqual(out.returncode, 2)
        self.assertIn("--allow-exposed", out.stderr)

    def test_07_down_stops_everything(self):
        out = _run([sys.executable, "-B", str(SANDBOX), "--state-dir", str(self.state), "down"])
        self.assertEqual(out.returncode, 0, out.stderr)
        status = _run([sys.executable, "-B", str(SANDBOX), "--state-dir", str(self.state), "status"])
        self.assertNotEqual(status.returncode, 0)
        for pid in [self.session["serverPid"], *self.session["mockPids"]]:
            self.assertFalse(Path(f"/proc/{pid}").exists(), f"pid {pid} survived `down`")


class TestGitHubRelay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="arena-relay-")
        root = Path(cls.tmp.name)
        cls.config = root / "config.json"

        seed = root / "seed"
        seed.mkdir()
        _git(["init", "-q", "-b", "main"], seed)
        (seed / "README.md").write_text("# relay host\n")
        (seed / "project.py").write_text("print('a project file that must not enter the branch')\n")
        _git(["add", "."], seed)
        _git(["commit", "-qm", "seed"], seed)
        cls.remote = root / "remote.git"
        _git(["clone", "-q", "--bare", str(seed), str(cls.remote)], root)

        cls.workdir = root / "work"
        out = _run([sys.executable, "-B", str(RELAY), "--config", str(cls.config),
                    "init", "--repo", str(cls.remote), "--workdir", str(cls.workdir)])
        assert out.returncode == 0, out.stdout + out.stderr

        # A bridge for the worker to drive: the same launcher, one mock peer.
        cls.state = root / "state"
        started = _run([sys.executable, "-B", str(SANDBOX), "--state-dir", str(cls.state),
                        "up", "--port", "0", "--peers", "1", "--detach", "--json"])
        assert started.returncode == 0, started.stdout + started.stderr
        cls.session = json.loads(started.stdout)
        cls.token = Path(cls.session["tokenFile"]).read_text(encoding="utf-8").strip()
        cls.env = {"BRIDGE_URL": cls.session["url"], "BRIDGE_TOKEN": cls.token}

    @classmethod
    def tearDownClass(cls):
        _run([sys.executable, "-B", str(SANDBOX), "--state-dir", str(cls.state), "down"])
        cls.tmp.cleanup()

    def relay(self, *args, env=None, timeout=120):
        return _run([sys.executable, "-B", str(RELAY), "--config", str(self.config), *args],
                    env={**self.env, **(env or {})}, timeout=timeout)

    def submit(self, job_type="ping", payload=None, extra=()):
        out = self.relay("submit", "--type", job_type,
                         "--payload", json.dumps(payload or {"probe": "test"}),
                         *extra, "--json")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        return json.loads(out.stdout)["id"]

    def test_01_init_keeps_the_project_out_of_the_branch(self):
        tree = _git(["ls-tree", "-r", "--name-only", "HEAD"], self.workdir)
        self.assertTrue(all(line.startswith(".arena-relay/") for line in tree.splitlines()), tree)
        self.assertNotIn("project.py", tree)
        self.assertEqual(_git(["rev-parse", "--abbrev-ref", "HEAD"], self.workdir).strip(), "arena-relay")
        branches = _git(["branch"], self.remote)
        self.assertIn("arena-relay", branches)

    def test_02_submit_then_worker_completes(self):
        job_id = self.submit()
        status = json.loads(self.relay("status", "--json").stdout)
        self.assertGreaterEqual(status["queued"], 1)
        out = self.relay("work", "--once", "--interval", "0", "--json")
        self.assertIn(json.loads(out.stdout)["action"], ("done", "expired"))
        result = json.loads(self.relay("result", job_id, "--json").stdout)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["id"], job_id)
        # `jobId` is the bridge's own job id, which is what a log or the Control
        # Center shows; the relay id is the file name. Keep both.
        self.assertNotEqual(result["jobId"], job_id)

    def test_03_two_workers_never_both_take_one_job(self):
        job_id = self.submit("ping", {"probe": "race"})
        procs = [
            subprocess.Popen([sys.executable, "-B", str(RELAY), "--config", str(self.config),
                              "work", "--once", "--interval", "0", "--json"],
                             cwd=str(HERE), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, env={**os.environ, **self.env})
            for _ in range(2)
        ]
        actions = []
        for proc in procs:
            out, err = proc.communicate(timeout=120)
            self.assertEqual(proc.returncode, 0, err)
            actions.append(json.loads(out.strip().splitlines()[-1])["action"])
        self.assertEqual(actions.count("done") + actions.count("error"), 1, actions)
        self.assertEqual(actions.count("idle"), 1, actions)
        result = json.loads(self.relay("result", job_id, "--json").stdout)
        self.assertTrue(result["ok"], result)

    def test_04_expired_job_is_reported_not_executed(self):
        job_id = self.submit("ping", {"probe": "stale"}, extra=("--ttl", "0.001"))
        time.sleep(0.2)
        out = self.relay("work", "--once", "--interval", "0", "--json")
        self.assertEqual(json.loads(out.stdout)["action"], "expired")
        result = json.loads(self.relay("result", job_id, "--json").stdout)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "expired")

    def test_05_dry_run_claims_and_releases(self):
        job_id = self.submit("ping", {"probe": "dry"})
        out = self.relay("work", "--once", "--interval", "0", "--dry-run", "--json",
                         env={"BRIDGE_TOKEN": "not-needed"})
        self.assertEqual(json.loads(out.stdout)["action"], "dry-run")
        result = self.relay("result", job_id, "--json")
        self.assertEqual(result.returncode, 1, "a dry run must not produce a result")
        self.assertFalse((self.workdir / ".arena-relay" / "claims" / f"{job_id}.json").exists())
        self.relay("work", "--once", "--interval", "0")

    def test_06_gc_prunes_finished_work(self):
        self.submit("ping", {"probe": "gc"})
        self.relay("work", "--once", "--interval", "0")
        out = self.relay("gc", "--keep-days", "0")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        status = json.loads(self.relay("status", "--json").stdout)
        self.assertEqual(status["finished"], 0)
        self.assertEqual(status["queued"], 0)

    def test_07_doctor_sees_the_bridge(self):
        out = self.relay("doctor")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("relay looks healthy", out.stdout)

    def _drain(self, job_id, passes=6):
        """Run the worker until this job has a result (other tests may leave work)."""
        for _ in range(passes):
            # `result` exits 1 for a failed job, which is a *result*, not an absence —
            # check for the document rather than the exit code.
            out = self.relay("result", job_id, "--json")
            if out.stdout.strip().startswith("{"):
                return json.loads(out.stdout)
            self.relay("work", "--once", "--interval", "0")
        self.fail(f"job {job_id} never produced a result")

    def test_09_tool_job_calls_mcp_on_the_worker(self):
        out = self.relay("submit", "--tool", "search_tools",
                         "--arguments", '{"query": "web", "limit": 3}', "--json")
        self.assertEqual(out.returncode, 0, out.stderr)
        job_id = json.loads(out.stdout)["id"]
        self.assertEqual(json.loads(self.relay("status", "--json").stdout)["queued"], 1)
        result = self._drain(job_id)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["tool"], "search_tools")
        self.assertGreaterEqual(result["result"]["total"], 1)

    def test_10_an_unknown_tool_is_reported_as_a_tool_error(self):
        out = self.relay("submit", "--tool", "not_a_real_tool", "--json")
        job_id = json.loads(out.stdout)["id"]
        result = self._drain(job_id)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "error")
        self.assertIn("not_a_real_tool", json.dumps(result).lower())

    def test_11_submit_needs_exactly_one_of_type_or_tool(self):
        neither = self.relay("submit", "--payload", "{}")
        self.assertEqual(neither.returncode, 2)
        self.assertIn("exactly one of --type", neither.stderr)
        both = self.relay("submit", "--type", "ping", "--tool", "web_fetch", "--payload", "{}")
        self.assertEqual(both.returncode, 2)
        bad = self.relay("submit", "--tool", "web_fetch", "--arguments", "{oops")
        self.assertEqual(bad.returncode, 2)
        self.assertIn("not valid JSON", bad.stderr)

    def test_08_submit_validates_the_payload(self):
        out = self.relay("submit", "--type", "ping", "--payload", "not json")
        self.assertEqual(out.returncode, 2)
        self.assertIn("payload is not valid JSON", out.stderr)
        out = self.relay("submit", "--type", "ping", "--payload", "[1,2]")
        self.assertEqual(out.returncode, 2)
        self.assertIn("JSON object", out.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
