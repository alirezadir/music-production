from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import watch_stems


AIFF_HEADER = b"FORM" + (32).to_bytes(4, "big") + b"AIFF" + b"\x00" * 32


class WatchStemsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.input_dir = self.root / "in"
        self.output_root = self.root / "out"
        self.state_path = self.output_root / ".state.json"
        self.env_file = self.root / ".env"
        self.input_dir.mkdir()
        self.env_file.write_text("LALAL_LICENSE=test-key\n", encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def write_audio(self, name: str, extra: bytes = b"") -> Path:
        path = self.input_dir / name
        path.write_bytes(AIFF_HEADER + extra)
        return path

    def make_watcher(self, runner, **overrides):
        options = {
            "input_dir": self.input_dir,
            "output_root": self.output_root,
            "state_path": self.state_path,
            "cli_path": self.root / "lalal-stems",
            "env_file": self.env_file,
            "stems": ("vocals", "bass", "synth"),
            "splitter": "auto",
            "stable_polls": 1,
            "settle_seconds": 0,
            "api_poll_interval": 2,
            "retry_failed": False,
            "runner": runner,
        }
        options.update(overrides)
        return watch_stems.StemWatcher(**options)

    def test_initialize_existing_baselines_without_processing(self):
        self.write_audio("existing.aiff")
        state, added = watch_stems.initialize_existing(
            self.input_dir, self.state_path
        )
        self.assertEqual(added, 1)
        self.assertEqual(state["files"]["existing.aiff"]["status"], "baseline")

    def test_new_file_processes_once_with_expected_options(self):
        watch_stems.initialize_existing(self.input_dir, self.state_path)
        self.write_audio("new.aiff")
        calls = []

        def runner(command, **kwargs):
            calls.append((command, kwargs))
            return SimpleNamespace(returncode=0)

        watcher = self.make_watcher(runner)
        self.assertEqual(watcher.scan(), 1)
        self.assertEqual(watcher.scan(), 0)
        self.assertEqual(len(calls), 1)
        command = calls[0][0]
        self.assertIn("vocals", command)
        self.assertIn("bass", command)
        self.assertIn("synth", command)
        self.assertIn("--resume", command)
        self.assertIn("--delete-remote", command)
        self.assertNotIn("--dereverb", command)
        self.assertEqual(calls[0][1]["env"]["LALAL_LICENSE"], "test-key")

    def test_failed_file_does_not_retry_until_it_changes(self):
        watch_stems.initialize_existing(self.input_dir, self.state_path)
        path = self.write_audio("failed.aiff")
        calls = []

        def runner(command, **kwargs):
            calls.append(command)
            return SimpleNamespace(returncode=1)

        watcher = self.make_watcher(runner)
        self.assertEqual(watcher.scan(), 1)
        self.assertEqual(watcher.scan(), 0)
        path.write_bytes(AIFF_HEADER + b"changed")
        self.assertEqual(watcher.scan(), 1)
        self.assertEqual(len(calls), 2)
        self.assertIn("--overwrite", calls[1])

    def test_state_is_atomic_and_private(self):
        watch_stems.initialize_existing(self.input_dir, self.state_path)
        payload = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(payload["version"], 1)
        self.assertEqual(self.state_path.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
