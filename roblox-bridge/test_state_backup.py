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


if __name__ == "__main__":
    unittest.main()
