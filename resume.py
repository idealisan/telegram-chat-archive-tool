"""Byte/chunk resume helpers for interrupted media downloads.

Partial files live next to the destination as ``{message_id}.tmp``.
A sidecar ``{message_id}.tmp.progress`` records which 128 KiB offsets are
already on disk so a later run can skip those Telegram requests.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

STATE_VERSION = 1
CHUNK_SIZE = 128 * 1024


def progress_path(tmp_path: Path) -> Path:
    return tmp_path.with_name(tmp_path.name + ".progress")


def chunk_length(offset: int, file_size: int, chunk_size: int = CHUNK_SIZE) -> int:
    if offset >= file_size:
        return 0
    return min(chunk_size, file_size - offset)


def all_chunk_offsets(file_size: int, chunk_size: int = CHUNK_SIZE) -> list[int]:
    if file_size <= 0:
        return []
    return list(range(0, file_size, chunk_size))


def completed_bytes(done_offsets: set[int] | list[int], file_size: int, chunk_size: int = CHUNK_SIZE) -> int:
    return sum(chunk_length(offset, file_size, chunk_size) for offset in done_offsets)


def load_state(tmp_path: Path) -> dict | None:
    path = progress_path(tmp_path)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or data.get("version") != STATE_VERSION:
        return None
    return data


def save_state(tmp_path: Path, state: dict) -> None:
    path = progress_path(tmp_path)
    payload = dict(state)
    payload["version"] = STATE_VERSION
    tmp_state = path.with_name(path.name + ".tmp")
    encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    with open(tmp_state, "w", encoding="utf-8") as fh:
        fh.write(encoded)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_state, path)


def clear_resume_files(tmp_path: Path) -> None:
    for path in (tmp_path, progress_path(tmp_path), progress_path(tmp_path).with_name(progress_path(tmp_path).name + ".tmp")):
        try:
            if path.exists():
                path.unlink()
        except OSError:
            pass


def fsync_file(fh) -> None:
    fh.flush()
    os.fsync(fh.fileno())


def parallel_state_matches(state: dict | None, file_size: int, chunk_size: int, workers: int) -> bool:
    if not state or state.get("mode") != "parallel":
        return False
    return (
        int(state.get("size") or 0) == file_size
        and int(state.get("chunk_size") or 0) == chunk_size
        and int(state.get("workers") or 0) == workers
    )


def sequential_state_matches(state: dict | None, file_size: int | None) -> bool:
    if not state or state.get("mode") != "sequential":
        return False
    recorded = state.get("size")
    if file_size is None or recorded in (None, ""):
        return True
    return int(recorded) == file_size


def cleanup_resume_files(media_dir: str) -> tuple[int, int]:
    """Keep resumable tmp+sidecar pairs; drop unsafe leftovers.

    Legacy ``.tmp`` files without a sidecar are removed: older parallel
    downloads preallocated the full size with holes, so keeping them could
    make a later run treat an incomplete file as finished.
    """
    kept = 0
    removed = 0
    root = Path(media_dir)
    if not root.exists():
        return kept, removed

    tmp_files = list(root.rglob("*.tmp"))
    progress_files = list(root.rglob("*.tmp.progress"))

    for tmp in tmp_files:
        state = load_state(tmp)
        if _tmp_is_resumable(tmp, state):
            kept += 1
            continue
        clear_resume_files(tmp)
        removed += 1

    for progress in progress_files:
        tmp = progress.with_name(progress.name[: -len(".progress")])
        if not tmp.exists():
            try:
                progress.unlink()
                removed += 1
            except OSError:
                pass
    return kept, removed


def _tmp_is_resumable(tmp_path: Path, state: dict | None) -> bool:
    if not tmp_path.is_file() or state is None:
        return False
    try:
        size_on_disk = tmp_path.stat().st_size
    except OSError:
        return False
    mode = state.get("mode")
    recorded = state.get("size")
    if mode == "parallel":
        if recorded is None:
            return False
        expected = int(recorded)
        done = state.get("done") or []
        return size_on_disk == expected and isinstance(done, list)
    if mode == "sequential":
        if size_on_disk <= 0:
            return False
        if recorded not in (None, "") and size_on_disk > int(recorded):
            return False
        return True
    return False
