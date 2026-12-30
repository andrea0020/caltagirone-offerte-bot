import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from scan_checkpoint import DurableCheckpoint


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.cwd = Path.cwd()
        os.chdir(self.root.name)
        Path("data").mkdir()
        self.path = Path("data/spesavicino-cache.json")
        self.state = {"dailyBatchesUsed": 50, "budgetDay": "2026-12-30",
                      "activeLease": {"id": "test", "day": "2026-12-30",
                                      "slots": 18, "started": True},
                      "lastRequestAt": 100.0}
        self.cache = {"_scheduler_v1": self.state, "fake_document": {"pages": {"0": True}}}
        self.seen = []

    def tearDown(self):
        os.chdir(self.cwd)
        self.root.cleanup()

    def runner(self, command, **kwargs):
        self.seen.append((command, json.loads(self.path.read_text())))

    def test_partial_checkpoint_keeps_full_lease(self):
        cp = DurableCheckpoint(self.path, "test", 68, 50, runner=self.runner, clock=lambda: 120)
        self.state["dailyBatchesUsed"] = 55
        self.assertFalse(cp.maybe(self.cache))
        self.assertFalse(self.seen)
        self.state["dailyBatchesUsed"] = 56
        self.assertTrue(cp.maybe(self.cache))
        self.assertEqual(len(self.seen), 2)
        for command, data in self.seen:
            self.assertEqual(data["_scheduler_v1"]["dailyBatchesUsed"], 68)
            self.assertEqual(data["_scheduler_v1"]["lastRequestAt"], 120)
            self.assertEqual(data["fake_document"], self.cache["fake_document"])
        self.assertEqual(json.loads(self.path.read_text()), self.cache)
        self.assertEqual(self.state["dailyBatchesUsed"], 56)
        self.assertEqual(self.state["lastRequestAt"], 100)
        self.assertFalse(cp.maybe(self.cache))
        self.assertIn("--only", self.seen[0][0])
        self.assertEqual(self.seen[1][0], ["git", "push", "origin", "HEAD:main"])

    def test_failed_push_restores_local_actual_account(self):
        def fail(command, **kwargs):
            self.runner(command, **kwargs)
            raise subprocess.TimeoutExpired(command, 30)
        cp = DurableCheckpoint(self.path, "test", 68, 50, runner=fail)
        self.state["dailyBatchesUsed"] = 56
        self.assertFalse(cp.maybe(self.cache))
        self.assertEqual(json.loads(self.path.read_text()), self.cache)
        self.assertEqual(self.state["dailyBatchesUsed"], 56)
        self.assertFalse(cp.maybe(self.cache))

    def test_wrong_lease_and_overrun_never_push(self):
        cp = DurableCheckpoint(self.path, "test", 68, 50, runner=self.runner)
        self.state["dailyBatchesUsed"] = 56
        self.state["activeLease"]["id"] = "other"
        self.assertFalse(cp.maybe(self.cache))
        self.state["activeLease"]["id"] = "test"
        self.state["dailyBatchesUsed"] = 69
        self.assertFalse(cp.maybe(self.cache))
        self.assertFalse(self.seen)


if __name__ == "__main__":
    unittest.main()
