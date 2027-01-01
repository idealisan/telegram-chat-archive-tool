"""Unit tests for photo-size selection, download completeness, and disk reserve."""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / ".venv/lib/python3.12/site-packages"))

from telethon.tl.types import (  # noqa: E402
    PhotoCachedSize,
    PhotoSize,
    PhotoSizeProgressive,
    PhotoStrippedSize,
)

import downloader  # noqa: E402
import utils  # noqa: E402


class PhotoSizeSelectionTests(unittest.TestCase):
    def test_prefers_largest_photo_over_trailing_stripped_thumb(self):
        photo = SimpleNamespace(
            sizes=[
                PhotoSize(type="m", w=320, h=320, size=12_000),
                PhotoSize(type="y", w=1280, h=1280, size=180_000),
                PhotoStrippedSize(type="i", bytes=b"\x01\x08\x08" + b"\x00" * 20),
            ],
            video_sizes=None,
        )
        best = downloader._select_best_photo_size(photo)
        self.assertIsInstance(best, PhotoSize)
        self.assertEqual(best.type, "y")
        self.assertEqual(downloader._photo_size_bytes(best), 180_000)

    def test_progressive_size_uses_largest_chunk(self):
        size = PhotoSizeProgressive(type="y", w=1280, h=720, sizes=[20_000, 80_000, 150_000])
        self.assertEqual(downloader._photo_size_bytes(size), 150_000)

    def test_cached_size_reports_payload_length(self):
        size = PhotoCachedSize(type="m", w=320, h=320, bytes=b"jpeg-bytes")
        self.assertEqual(downloader._photo_size_bytes(size), len(b"jpeg-bytes"))


class DownloadCompletenessTests(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = ROOT / "TMP" / "test_download_fixes"
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.tmp_dir / "sample.bin"

    def test_rejects_truncated_file(self):
        self.path.write_bytes(b"abc")
        with self.assertRaises(IOError):
            downloader._assert_download_complete(self.path, known_size=10, received=3)

    def test_rejects_preallocated_hole_when_received_short(self):
        self.path.write_bytes(b"\x00" * 10)
        with self.assertRaises(IOError):
            downloader._assert_download_complete(self.path, known_size=10, received=4)

    def test_accepts_exact_size(self):
        self.path.write_bytes(b"0123456789")
        downloader._assert_download_complete(self.path, known_size=10, received=10)


class DateRangeTests(unittest.TestCase):
    def test_date_only_end_covers_whole_local_day(self):
        start = utils.parse_user_datetime("2024-05-01")
        end = utils.parse_user_datetime("2024-05-01", end_of_day=True)
        self.assertIsNotNone(start)
        self.assertIsNotNone(end)
        self.assertLess(start, end)
        self.assertTrue(utils.datetime_in_range(start, start, end))
        self.assertTrue(utils.datetime_in_range(end, start, end))

    def test_rejects_invalid_datetime(self):
        with self.assertRaises(ValueError):
            utils.parse_user_datetime("05-01-2024")

    def test_open_bounds(self):
        stamp = utils.parse_user_datetime("2024-05-02 12:00")
        self.assertTrue(utils.datetime_in_range(stamp, None, None))
        self.assertFalse(
            utils.datetime_in_range(
                stamp,
                utils.parse_user_datetime("2024-05-03"),
                None,
            )
        )


class StatusShadowRegressionTests(unittest.TestCase):
    def test_run_download_does_not_rebind_reporter_status(self):
        # The media helper returns (path, status). Binding that result to the
        # name ``status`` made Python treat reporter.status as a local variable.
        self.assertIn("status", downloader.run_download.__code__.co_names)
        self.assertNotIn("status", downloader.run_download.__code__.co_varnames)


class DiskReserveTests(unittest.TestCase):
    def test_percent_reserve_uses_volume_size(self):
        total = 100 * (1024 ** 3)
        self.assertEqual(utils.required_free_bytes(total, 10, 0), 10 * (1024 ** 3))

    def test_gb_floor_wins_when_larger_than_percent(self):
        total = 50 * (1024 ** 3)
        self.assertEqual(utils.required_free_bytes(total, 10, 8), 8 * (1024 ** 3))


if __name__ == "__main__":
    unittest.main()
