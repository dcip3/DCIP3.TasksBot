"""Preview frames go where there is room for them.

XD3's system disk filled up to 1.2 GB while its E: had 148 GB free. Every
preview it took wrote its converted frames to the system temp folder and
failed with "No space left on device" - ten times over three previews of one
render, until the bot gave up and told the user the preview keeps failing.
"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import deadline_preview_worker as worker

GB = 1024 ** 3


class TempDirWithRoomTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.system = self.root / "C" / "Temp" / "PreviewTemp"
        self.system.mkdir(parents=True)
        self.big = self.root / "E"
        self.small = self.root / "F"
        for drive in (self.big, self.small):
            drive.mkdir()
        self.free = {self.root / "C": 1.2 * GB, self.system: 1.2 * GB, self.big: 148 * GB, self.small: 9 * GB}

    def choose(self, needed: int) -> Path:
        def free_bytes(path):
            return int(self.free[Path(path)])

        def same_disk(a, b):
            return Path(a) == Path(b) or self.system.is_relative_to(Path(a))

        with mock.patch.object(worker, "_free_bytes", side_effect=free_bytes), mock.patch.object(
            worker, "_local_fixed_drives", return_value=[self.root / "C", self.big, self.small]
        ), mock.patch.object(worker, "_same_disk", side_effect=same_disk):
            return worker._temp_dir_with_room(self.system, needed)

    def test_a_full_system_disk_sends_the_frames_to_the_roomiest_disk(self) -> None:
        chosen = self.choose(2 * GB)
        self.assertEqual(chosen, self.big / worker._FALLBACK_TEMP_FOLDER)
        self.assertTrue(chosen.is_dir())

    def test_a_system_disk_with_room_is_kept(self) -> None:
        self.free[self.system] = 50 * GB
        self.assertEqual(self.choose(2 * GB), self.system)

    def test_the_headroom_counts(self) -> None:
        # 1.2 GB free, 0.5 GB of frames: fits on paper, not with the encoder's
        # own files beside them.
        self.assertEqual(self.choose(GB // 2), self.big / worker._FALLBACK_TEMP_FOLDER)

    def test_no_disk_with_room_keeps_the_default_and_says_so(self) -> None:
        self.free[self.big] = 1 * GB
        with self.assertLogs(level="WARNING") as logs:
            self.assertEqual(self.choose(20 * GB), self.system)
        self.assertIn("no other local disk has more room", "\n".join(logs.output))

    def test_unknown_free_space_changes_nothing(self) -> None:
        with mock.patch.object(worker, "_free_bytes", return_value=None):
            self.assertEqual(worker._temp_dir_with_room(self.system, 50 * GB), self.system)


class FrameEstimateTests(unittest.TestCase):
    def test_bmp_size_comes_from_the_frame_header(self) -> None:
        frames = [Path(f"f{i}.exr") for i in range(25)]
        with mock.patch.object(worker, "_header_resolution", return_value="4096x2160"):
            estimate = worker._estimated_bmp_bytes(frames)
        self.assertEqual(estimate, 25 * (4096 * 3 * 2160 + 54))

    def test_an_unreadable_header_falls_back_to_a_generous_guess(self) -> None:
        with mock.patch.object(worker, "_header_resolution", return_value=None):
            estimate = worker._estimated_bmp_bytes([Path("missing.exr")] * 10)
        self.assertEqual(estimate, 10 * 64 * 1024 ** 2)

    def test_no_frames_need_no_room(self) -> None:
        self.assertEqual(worker._estimated_bmp_bytes([]), 0)


@unittest.skipUnless(os.name == "nt", "Windows drive letters")
class LocalDriveTests(unittest.TestCase):
    def test_subst_drives_are_not_offered(self) -> None:
        import subprocess

        listing = subprocess.run("subst", capture_output=True, text=True, shell=True).stdout
        substs = {line[0].upper() for line in listing.splitlines() if line[1:3] == ":\\"}
        drives = {d.anchor[0].upper() for d in worker._local_fixed_drives()}
        self.assertTrue(drives, "this machine has fixed disks")
        self.assertFalse(drives & substs, f"subst drives offered: {drives & substs}")


if __name__ == "__main__":
    unittest.main()
