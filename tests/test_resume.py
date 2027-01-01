"""Unit tests for chunk-level download resume metadata."""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / ".venv/lib/python3.12/site-packages"))

import downloader  # noqa: E402
import resume  # noqa: E402


class ResumeStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = ROOT / "TMP" / "test_resume"
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self.tmp = self.tmp_dir / "42.tmp"

    def test_chunk_lengths_cover_file_without_overlap(self):
        size = resume.CHUNK_SIZE * 2 + 100
        offsets = resume.all_chunk_offsets(size)
        self.assertEqual(offsets, [0, resume.CHUNK_SIZE, resume.CHUNK_SIZE * 2])
        total = sum(resume.chunk_length(offset, size) for offset in offsets)
        self.assertEqual(total, size)
        self.assertEqual(resume.chunk_length(resume.CHUNK_SIZE * 2, size), 100)

    def test_completed_bytes_counts_only_finished_offsets(self):
        size = resume.CHUNK_SIZE + 50
        done = {0}
        self.assertEqual(resume.completed_bytes(done, size), resume.CHUNK_SIZE)
        done.add(resume.CHUNK_SIZE)
        self.assertEqual(resume.completed_bytes(done, size), size)

    def test_roundtrip_parallel_sidecar(self):
        resume.save_state(
            self.tmp,
            {
                "mode": "parallel",
                "size": 1000,
                "chunk_size": resume.CHUNK_SIZE,
                "workers": 16,
                "done": [0],
            },
        )
        state = resume.load_state(self.tmp)
        self.assertTrue(resume.parallel_state_matches(state, 1000, resume.CHUNK_SIZE, 16))
        self.assertEqual(state["done"], [0])

    def test_cleanup_keeps_sidecar_pair_and_drops_legacy_tmp(self):
        media = self.tmp_dir / "media"
        media.mkdir(exist_ok=True)
        legacy = media / "1.tmp"
        legacy.write_bytes(b"\x00" * 64)
        kept_tmp = media / "2.tmp"
        kept_tmp.write_bytes(b"\x00" * 1000)
        resume.save_state(
            kept_tmp,
            {
                "mode": "parallel",
                "size": 1000,
                "chunk_size": resume.CHUNK_SIZE,
                "workers": 16,
                "done": [0],
            },
        )
        orphan = media / "3.tmp.progress"
        orphan.write_text("{}", encoding="utf-8")

        kept, removed = resume.cleanup_resume_files(str(media))
        self.assertEqual(kept, 1)
        self.assertGreaterEqual(removed, 2)
        self.assertFalse(legacy.exists())
        self.assertTrue(kept_tmp.exists())
        self.assertTrue(resume.progress_path(kept_tmp).exists())
        self.assertFalse(orphan.exists())


class ParallelResumeDownloadTests(unittest.IsolatedAsyncioTestCase):
    async def test_resume_skips_chunks_already_recorded(self):
        tmp_dir = ROOT / "TMP" / "test_resume_parallel"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp = tmp_dir / "7.tmp"
        size = resume.CHUNK_SIZE + 32
        payload = bytes([i % 256 for i in range(size)])
        tmp.write_bytes(payload[: resume.CHUNK_SIZE] + b"\x00" * 32)
        resume.save_state(
            tmp,
            {
                "mode": "parallel",
                "size": size,
                "chunk_size": resume.CHUNK_SIZE,
                "workers": downloader._PARALLEL_WORKERS,
                "done": [0],
            },
        )
        requested: list[int] = []

        class FakeClient:
            async def iter_download(self, file, offset=0, **kwargs):
                requested.append(offset)
                end = min(offset + resume.CHUNK_SIZE, size)
                yield payload[offset:end]

        received = await downloader._download_parallel_chunks(
            FakeClient(),
            SimpleNamespace(),
            tmp,
            size,
            progress_cb=None,
        )
        self.assertEqual(received, size)
        self.assertEqual(requested, [resume.CHUNK_SIZE])
        self.assertEqual(tmp.read_bytes(), payload)


if __name__ == "__main__":
    unittest.main()
