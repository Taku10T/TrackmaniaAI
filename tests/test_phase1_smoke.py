from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from attempt_manager import AttemptManager
from env_wrapper import TrackmaniaEnvWrapper


class Phase1SmokeTests(unittest.TestCase):
    def test_dry_run_progress_is_action_driven(self) -> None:
        env = TrackmaniaEnvWrapper(
            {
                "backend": "dry_run",
                "dry_run": {
                    "progress_per_throttle": 0.10,
                    "completion_progress": 0.95,
                },
            }
        )
        connection = env.connect()

        first = env.capture_observation()
        env.send_action({"throttle": 0.5, "steer": 0.0, "brake": 0.0, "recover": False})
        second = env.capture_observation()
        env.disconnect()

        self.assertEqual(connection["backend"], "dry_run")
        self.assertEqual(first["progress"], 0.0)
        self.assertGreater(second["progress"], first["progress"])
        self.assertEqual(second["source"], "simulated")

    def test_windows_tminterface_backend_is_explicit_todo(self) -> None:
        env = TrackmaniaEnvWrapper({"backend": "windows_tminterface"})

        with self.assertRaises(NotImplementedError):
            env.connect()

    def test_attempt_manager_writes_summary_to_configured_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = {
                "env": {
                    "backend": "dry_run",
                    "dry_run": {
                        "progress_per_throttle": 0.20,
                        "completion_progress": 0.95,
                    },
                },
                "paths": {
                    "memory_dir": str(root / "memory"),
                    "summaries_dir": str(root / "summaries"),
                },
                "training": {"max_steps_per_attempt": 8},
            }

            summary = AttemptManager(config=config).run_track("phase1_smoke", attempts=2)
            summary_path = root / "summaries" / "phase1_smoke.json"
            memory_path = root / "memory" / "phase1_smoke.json"

            self.assertTrue(summary_path.exists())
            self.assertTrue(memory_path.exists())
            self.assertEqual(summary["track_id"], "phase1_smoke")
            self.assertEqual(len(summary["attempts"]), 2)

            written = json.loads(summary_path.read_text(encoding="utf-8"))
            self.assertEqual(written["track_id"], "phase1_smoke")


if __name__ == "__main__":
    unittest.main()
