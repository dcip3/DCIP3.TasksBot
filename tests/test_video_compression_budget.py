"""Compressing a preview for Telegram has a time budget.

Up to ten ffmpeg runs were each allowed to take as long as they liked; one
stuck run held the delivery while the user heard nothing. Past the budget
the original is kept, and the caller sends its "too large" message instead.
"""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456:ABCDEFabcdef1234567890")
os.environ.setdefault("DEADLINE_API_URL", "https://example.local/api")
os.environ.setdefault(
    "ENCRYPTION_KEY", "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="
)

from app.integrations import video_helpers


class CompressionBudgetTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.video = Path(self._tmp.name) / "preview.mp4"
        self.video.write_bytes(b"x" * (2 * 1024 * 1024))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _compress(self, run):
        with mock.patch.object(video_helpers.subprocess, "run", side_effect=run), mock.patch(
            "app.core.maintenance.get_video_duration", return_value=10
        ):
            return video_helpers.compress_video_if_needed(self.video, max_size_mb=1)

    def test_every_ffmpeg_run_is_bounded(self) -> None:
        timeouts = []

        def run(cmd, **kwargs):
            timeouts.append(kwargs.get("timeout"))
            raise subprocess.CalledProcessError(1, cmd)

        self._compress(run)
        self.assertTrue(timeouts)
        self.assertTrue(all(t and t <= video_helpers._COMPRESSION_BUDGET_SECONDS for t in timeouts))

    def test_a_stuck_run_keeps_the_original(self) -> None:
        def run(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

        self.assertEqual(self._compress(run), self.video)
        self.assertTrue(self.video.exists())

    def test_no_run_starts_past_the_budget(self) -> None:
        calls = []

        def run(cmd, **kwargs):
            calls.append(cmd)
            raise subprocess.CalledProcessError(1, cmd)

        clock = iter([0.0] + [10_000.0] * 50)
        with mock.patch.object(video_helpers.time, "monotonic", side_effect=lambda: next(clock)):
            self._compress(run)
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
