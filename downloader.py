"""Core downloader for tg-down."""

import asyncio
import errno
import mimetypes
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

from telethon import TelegramClient
from telethon.errors import AuthKeyDuplicatedError, FloodWaitError, SessionPasswordNeededError
from telethon.tl.types import (
    Channel,
    Chat,
    InputPhotoFileLocation,
    Message,
    MessageMediaDocument,
    MessageMediaPhoto,
    MessageService,
    PhotoCachedSize,
    PhotoPathSize,
    PhotoSize,
    PhotoSizeEmpty,
    PhotoSizeProgressive,
    PhotoStrippedSize,
    User,
    VideoSize,
)
from telethon.utils import stripped_photo_to_jpg

try:
    from telethon.client.downloads import _CdnRedirect
except ImportError:  # pragma: no cover - private Telethon symbol
    _CdnRedirect = None

import db
import resume
import utils
from reporter import confirm, log, message_progress_line, progress, progress_end, prompt, status


# ---------------------------------------------------------------------------
# Dialog target: everything the pipeline needs for the selected conversation.
# - ref:       entity (or "me") passed to Telethon calls
# - key:       stable DB/cursor key: 'me' | 'user:1' | 'chat:2' | 'channel:3'
# - label:     human-readable dialog name for logs
# - namespace: media-dir segment; None for Saved Messages (legacy layout),
#              'dialogs/<label>_<key>' for everything else
# ---------------------------------------------------------------------------

def peer_key_of(entity) -> str:
    """Stable per-dialog key. Saved Messages (self) is always 'me'."""
    if entity == "me" or getattr(entity, "is_self", False):
        return "me"
    eid = getattr(entity, "id", "?")
    if isinstance(entity, User):
        return f"user:{eid}"
    if isinstance(entity, Channel):
        return f"channel:{eid}"
    if isinstance(entity, Chat):
        return f"chat:{eid}"
    return f"id:{eid}"


def make_target(ref, name: str | None = None) -> SimpleNamespace:
    """Bundle ref + key + label + media namespace for one dialog."""
    key = peer_key_of(ref)
    label = name or ("Saved Messages" if key == "me" else key)
    namespace = None
    if key != "me":
        seg = utils.safe_filename(f"{label}_{key}", max_len=64).replace(":", "-")
        namespace = f"dialogs/{seg or key.replace(':', '-')}"
    return SimpleNamespace(ref=ref, key=key, label=label, namespace=namespace)


# Network-level exceptions worth retrying
_NETWORK_ERRORS = (
    ConnectionError,
    OSError,
    asyncio.TimeoutError,
    TimeoutError,
)

# Max reconnect attempts before giving up (0 = retry forever)
MAX_RETRIES = 0
RETRY_BASE_DELAY = 5     # seconds
RETRY_MAX_DELAY  = 300   # seconds (5 min cap)

# Parallel download settings — mirrors the official clients:
# tdesktop uses kMaxFileQueries = 16 in-flight 128 KB parts per file
# (Telegram/SourceFiles/storage/file_download.cpp); MTProto executes the
# concurrent part requests in parallel server-side over the connection.
_PARALLEL_THRESHOLD_MB = 2    # files >= 2 MB use parallel download (16 x 128 KB = one full round)
_PARALLEL_WORKERS = 16        # concurrent in-flight part requests (official: 16)
_CHUNK_SIZE = 128 * 1024      # bytes per part (official kPartSize; must divide 1 MB and be a multiple of 4 096)

# Progress display settings
_PROGRESS_UPDATE_INTERVAL = 0.75  # seconds between terminal refreshes

# Disk-space polling: when the disk fills up, wait this long between
# rechecks instead of aborting — resumes automatically once space is freed.
_DISK_POLL_SECONDS = 60


def _resume_bytes_on_disk(tmp_path: Path, known_size: int | None, use_parallel: bool) -> int:
    state = resume.load_state(tmp_path)
    if use_parallel and known_size and resume.parallel_state_matches(
        state, known_size, _CHUNK_SIZE, _PARALLEL_WORKERS
    ):
        return resume.completed_bytes(state.get("done") or [], known_size, _CHUNK_SIZE)
    if tmp_path.exists():
        return tmp_path.stat().st_size
    return 0


def _fmt_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def _make_progress_callback(total: int | None, filename: str):
    """Return a Telethon progress_callback that reports through the reporter."""
    start = time.monotonic()
    last: dict = {
        "received": 0,
        "t": start,
        "shown_received": 0,
        "shown_t": start,
    }

    def callback(received: int, total_bytes: int):
        now = time.monotonic()
        size_total = total_bytes or total or 0
        is_complete = bool(size_total and received >= size_total)
        dt_since_refresh = now - last["shown_t"]

        if not is_complete and dt_since_refresh < _PROGRESS_UPDATE_INTERVAL:
            last["received"] = received
            last["t"] = now
            return

        shown_dt = now - last["shown_t"]
        speed = (received - last["shown_received"]) / shown_dt if shown_dt > 0 else 0
        last["received"] = received
        last["t"] = now
        last["shown_received"] = received
        last["shown_t"] = now
        progress(received, size_total or None, speed, filename)

    return callback


def _disk_limits(cfg: dict) -> tuple[float, float]:
    return (
        float(cfg.get("min_free_space_percent", 10) or 10),
        float(cfg.get("min_free_space_gb", 0) or 0),
    )


def _disk_space_ok(media_dir: str, cfg: dict) -> bool:
    min_percent, min_gb = _disk_limits(cfg)
    return utils.disk_space_ok(media_dir, min_percent, min_gb)


async def _wait_for_disk_space(
    media_dir: str,
    cfg: dict,
    poll_seconds: int = _DISK_POLL_SECONDS,
) -> None:
    """Wait until reserved free space is available, polling periodically.

    Called whenever the disk fills up mid-run (main loop and repair pass):
    downloads pause here and resume automatically once space is freed,
    instead of aborting and requiring a manual rerun.
    """
    min_percent, min_gb = _disk_limits(cfg)
    while True:
        if utils.disk_space_ok(media_dir, min_percent, min_gb):
            return
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        log(
            f"[DISK] {stamp} Low disk space: "
            f"{utils.disk_space_summary(media_dir, min_percent, min_gb)}. "
            f"Downloads paused — rechecking in {poll_seconds}s … "
            f"(Ctrl+C to abort)",
        )
        status(phase="disk-wait", detail=utils.disk_space_summary(media_dir, min_percent, min_gb))
        await asyncio.sleep(poll_seconds)


def _cleanup_tmp_files(media_dir: str):
    """Keep resumable partial downloads; drop unsafe leftovers from older runs."""
    kept, removed = resume.cleanup_resume_files(media_dir)
    if kept:
        log(f"[STARTUP] Kept {kept} partial download(s) for chunk-level resume.")
    if removed:
        log(f"[STARTUP] Removed {removed} incomplete or unsafe temp file(s) from a previous run.")


def _require_proxy_support(proxy) -> None:
    """Fail fast if proxy support is configured but the async backend is missing."""
    if not proxy:
        return

    try:
        import python_socks.async_.asyncio  # noqa: F401
    except ImportError as exc:
        raise RuntimeError(
            "Proxy support requires the 'python-socks[asyncio]' package. "
            "Reinstall dependencies with 'pip install -r requirements.txt'."
        ) from exc


def _build_client(cfg: dict) -> TelegramClient:
    proxy = utils.parse_proxy(cfg.get("proxy"))
    _require_proxy_support(proxy)
    if proxy:
        log(f"[NET] Using proxy {proxy[0]}://{proxy[1]}:{proxy[2]}")
    return TelegramClient(
        cfg["session_name"],
        cfg["api_id"],
        cfg["api_hash"],
        proxy=proxy,
    )


def _looks_like_bot_token(value: str) -> bool:
    token = (value or "").strip()
    if ":" not in token:
        return False
    left, right = token.split(":", 1)
    return left.isdigit() and len(right) >= 20


async def ensure_authorized(client: TelegramClient) -> None:
    """Connect and, if needed, run an interactive login through the reporter."""
    if not client.is_connected():
        await client.connect()
    if await client.is_user_authorized():
        return

    log("[AUTH] Telegram login required.")
    identity = (await prompt("Phone number or bot token: ")).strip()
    if not identity:
        raise RuntimeError("Login cancelled: empty phone number / bot token.")
    if _looks_like_bot_token(identity):
        await client.sign_in(bot_token=identity)
        return

    await client.send_code_request(identity)
    code = (await prompt("Login code: ")).strip()
    try:
        await client.sign_in(identity, code)
    except SessionPasswordNeededError:
        password = await prompt("Two-factor password: ", password=True)
        await client.sign_in(password=password)


def _session_db_path(session_name: str) -> Path:
    session_path = Path(session_name)
    if session_path.suffix == ".session":
        return session_path
    return session_path.with_suffix(".session")


def _delete_session_files(session_name: str) -> None:
    session_path = _session_db_path(session_name)
    extra_paths = [
        session_path,
        Path(f"{session_path}-journal"),
        Path(f"{session_path}-wal"),
        Path(f"{session_path}-shm"),
    ]
    for path in extra_paths:
        if path.exists():
            path.unlink()


async def _reauthorize_client(client: TelegramClient, cfg: dict, *, startup: bool) -> TelegramClient:
    phase = "startup" if startup else "download"
    log(
        f"[AUTH] Telegram invalidated the saved session during {phase} because it "
        "was used from multiple IP addresses."
    )
    await client.disconnect()
    client.session.delete()
    _delete_session_files(cfg["session_name"])
    log("[AUTH] Local session cleared. Please log in again when prompted.")

    new_client = _build_client(cfg)
    await ensure_authorized(new_client)
    return new_client


def _get_media_type(message) -> str | None:
    if not isinstance(message, Message):
        return None
    if message.photo:
        return "photo"
    if message.sticker:
        return "sticker"
    if message.gif:
        return "animation"
    if message.voice:
        return "voice"
    if message.video_note:
        return "video_note"
    if message.audio:
        return "audio"
    if message.video:
        return "video"
    if message.document:
        return "document"
    if message.web_preview:
        return "webpage"
    return None


def _message_to_dict(message) -> dict:
    from_id = getattr(message, "from_id", None)
    if from_id is not None:
        # PeerUser has user_id; PeerChannel/PeerChat carry channel_id/chat_id.
        from_id = (
            getattr(from_id, "user_id", None)
            or getattr(from_id, "channel_id", None)
            or getattr(from_id, "chat_id", None)
        )
    reply = getattr(message, "reply_to", None)
    return {
        "message_id": message.id,
        "date": message.date.isoformat() if message.date else None,
        "text": message.text or message.message,
        "from_id": from_id,
        "reply_to_msg_id": getattr(reply, "reply_to_msg_id", None),
        "raw_json": message.to_dict(),
    }


def _extract_message_links(message) -> list[dict]:
    text = getattr(message, "text", None) or getattr(message, "message", None) or ""
    return utils.extract_tme_links(text)


def _get_media_fingerprint(message) -> str | None:
    if getattr(message, "photo", None) and getattr(message.photo, "id", None) is not None:
        return f"photo:{message.photo.id}:{getattr(message.photo, 'access_hash', None)}"
    if getattr(message, "document", None) and getattr(message.document, "id", None) is not None:
        return f"document:{message.document.id}:{getattr(message.document, 'access_hash', None)}"
    return None


def _get_existing_media_path(
    db_path: str,
    media_dir: str,
    cfg: dict,
    message,
    peer: str,
    *,
    skip_missing: bool,
    allow_same_id: bool = True,
) -> str | None:
    """Return a reusable media path for *message*, or None to force download.

    allow_same_id=False must be used for linked (resolved) messages: their
    numeric IDs live in other chats, so a messages-table hit on the same ID
    would be a different file entirely. Fingerprint matching is still allowed.
    """
    existing_path = (
        db.get_media_path(db_path, peer, message.id) if allow_same_id else None
    )
    if not existing_path:
        existing_path = db.find_media_path_by_fingerprint(
            db_path,
            _get_media_fingerprint(message),
            media_dir,
            cfg.get("search_paths", []),
        )

    if not existing_path:
        return None

    if skip_missing:
        return existing_path

    resolved = db.resolve_media_path(
        media_dir,
        existing_path,
        cfg.get("search_paths", []),
    )
    if not resolved:
        return None

    # Reject previously saved photo thumbnails / truncated files so the
    # repair and reuse paths fetch the real media again.
    try:
        known_size = _resolve_download_source(message).known_size
        actual = resolved.stat().st_size
        if actual <= 0:
            return None
        if known_size is not None and actual != known_size:
            return None
    except Exception:
        pass
    return existing_path


async def _expand_grouped_messages(client, peer, message, cfg: dict) -> list[Message]:
    grouped_id = getattr(message, "grouped_id", None)
    if not grouped_id:
        return [message]

    window = max(int(cfg.get("group_scan_window", 12)), 0)
    if window == 0:
        return [message]

    start_id = max(1, message.id - window)
    end_id = message.id + window
    ids = list(range(start_id, end_id + 1))

    fetched = await client.get_messages(peer, ids=ids)
    if not isinstance(fetched, list):
        fetched = [fetched]

    grouped_messages = {
        candidate.id: candidate
        for candidate in fetched
        if isinstance(candidate, Message) and getattr(candidate, "grouped_id", None) == grouped_id
    }
    grouped_messages[message.id] = message
    return [grouped_messages[msg_id] for msg_id in sorted(grouped_messages)]


def _photo_size_rank(size) -> tuple[int, int]:
    """Rank Telegram photo sizes the same way Telethon's download_media does."""
    if isinstance(size, PhotoStrippedSize):
        return 1, len(size.bytes)
    if isinstance(size, PhotoCachedSize):
        return 1, len(size.bytes)
    if isinstance(size, PhotoSize):
        return 1, size.size
    if isinstance(size, PhotoSizeProgressive):
        return 1, max(size.sizes) if size.sizes else 0
    if isinstance(size, VideoSize):
        return 2, size.size or 0
    return 0, 0


def _select_best_photo_size(photo):
    """Return the largest downloadable photo/video size, skipping path outlines."""
    thumbs = [
        size
        for size in list(getattr(photo, "sizes", None) or [])
        + list(getattr(photo, "video_sizes", None) or [])
        if not isinstance(size, (PhotoPathSize, PhotoSizeEmpty))
    ]
    if not thumbs:
        return None
    return max(thumbs, key=_photo_size_rank)


def _photo_size_bytes(size) -> int | None:
    if isinstance(size, PhotoSize):
        return size.size
    if isinstance(size, PhotoSizeProgressive):
        return max(size.sizes) if size.sizes else None
    if isinstance(size, VideoSize):
        return size.size
    if isinstance(size, PhotoCachedSize):
        return len(size.bytes)
    if isinstance(size, PhotoStrippedSize):
        data = stripped_photo_to_jpg(size.bytes)
        return len(data)
    return None


def _resolve_download_source(message) -> SimpleNamespace:
    """Pick the Telethon file handle, expected size and extension for *message*.

    Photos must not be passed straight to iter_download(message): Telethon
    then uses photo.sizes[-1], which is often a stripped thumbnail.
    """
    media = getattr(message, "media", None)
    if isinstance(media, MessageMediaPhoto) and getattr(media, "photo", None):
        photo = media.photo
        size = _select_best_photo_size(photo)
        if size is None:
            raise ValueError("photo has no downloadable size")
        ext = ".mp4" if isinstance(size, VideoSize) else ".jpg"
        known_size = _photo_size_bytes(size)
        if isinstance(size, (PhotoCachedSize, PhotoStrippedSize)):
            payload = (
                stripped_photo_to_jpg(size.bytes)
                if isinstance(size, PhotoStrippedSize)
                else size.bytes
            )
            return SimpleNamespace(
                file=None,
                known_size=len(payload),
                ext=ext,
                inline_bytes=payload,
            )
        location = InputPhotoFileLocation(
            id=photo.id,
            access_hash=photo.access_hash,
            file_reference=photo.file_reference,
            thumb_size=size.type,
        )
        return SimpleNamespace(
            file=location,
            known_size=known_size,
            ext=ext,
            inline_bytes=None,
            dc_id=getattr(photo, "dc_id", None),
        )

    known_size = None
    if isinstance(media, MessageMediaDocument) and media.document:
        known_size = getattr(media.document, "size", None)
    return SimpleNamespace(
        file=message,
        known_size=known_size,
        ext="",
        inline_bytes=None,
        dc_id=None,
    )


def _is_cdn_redirect(exc: BaseException) -> bool:
    if _CdnRedirect is not None and isinstance(exc, _CdnRedirect):
        return True
    return type(exc).__name__ == "_CdnRedirect"


def _assert_download_complete(tmp_path: Path, known_size: int | None, received: int | None) -> None:
    if not tmp_path.exists():
        raise IOError("download produced no file")
    actual = tmp_path.stat().st_size
    if actual <= 0:
        raise IOError("download produced an empty file")
    if known_size is not None and actual != known_size:
        raise IOError(f"incomplete download: got {actual} bytes, expected {known_size}")
    if received is not None and known_size is not None and received != known_size:
        raise IOError(
            f"incomplete download: received {received} bytes, expected {known_size}"
        )


async def _download_via_telethon_media(client, message, tmp_path: Path, progress_cb) -> int:
    """Official download path: largest photo size, CDN decrypt, file-ref refresh."""
    resume.clear_resume_files(tmp_path)
    result = await client.download_media(
        message,
        file=str(tmp_path),
        progress_callback=progress_cb,
    )
    if not tmp_path.exists():
        raise IOError(f"download_media wrote no file ({result!r})")
    return tmp_path.stat().st_size


async def _download_sequential_resumable(client, file, tmp_path: Path, known_size, progress_cb, dc_id=None):
    """Sequential download that resumes from an existing partial .tmp file."""
    state = resume.load_state(tmp_path)
    if tmp_path.exists() and not resume.sequential_state_matches(state, known_size):
        resume.clear_resume_files(tmp_path)

    resume_offset = 0
    received = 0
    if tmp_path.exists():
        raw = tmp_path.stat().st_size
        # Telegram requires offsets aligned to 4 096 bytes
        resume_offset = (raw // 4096) * 4096
        if known_size is not None and resume_offset > known_size:
            resume.clear_resume_files(tmp_path)
            resume_offset = 0
        elif resume_offset < raw:
            with open(tmp_path, "r+b") as fh:
                fh.truncate(resume_offset)
                resume.fsync_file(fh)
        received = resume_offset
        if resume_offset:
            log(f"    [RESUME] {tmp_path.name}: sequential from {_fmt_size(resume_offset)}")

    resume.save_state(
        tmp_path,
        {"mode": "sequential", "size": known_size, "chunk_size": 4096},
    )

    if known_size is not None and received >= known_size and tmp_path.exists():
        if progress_cb:
            progress_cb(received, known_size)
        return received

    open_mode = "ab" if resume_offset > 0 else "wb"
    with open(tmp_path, open_mode) as fh:
        async for chunk in client.iter_download(
            file,
            offset=resume_offset,
            chunk_size=_CHUNK_SIZE,
            request_size=_CHUNK_SIZE,
            file_size=known_size,
            dc_id=dc_id,
        ):
            fh.write(chunk)
            resume.fsync_file(fh)
            received += len(chunk)
            if progress_cb:
                progress_cb(received, known_size or 0)
    return received


async def _download_one_chunk(client, file, offset: int, length: int, known_size: int, dc_id=None) -> bytes:
    """Fetch exactly one chunk starting at *offset*."""
    data = bytearray()
    async for part in client.iter_download(
        file,
        offset=offset,
        chunk_size=_CHUNK_SIZE,
        request_size=_CHUNK_SIZE,
        file_size=known_size,
        dc_id=dc_id,
        limit=1,
    ):
        data.extend(part)
        break
    if len(data) < length:
        raise IOError(f"short chunk at offset {offset}: got {len(data)} bytes, expected {length}")
    return bytes(data[:length])


async def _download_parallel_chunks(
    client, file, tmp_path: Path, known_size: int, progress_cb,
    n_workers: int = _PARALLEL_WORKERS,
    dc_id=None,
):
    """Download a large file in 128 KiB chunks and resume missing offsets.

    Completed offsets are recorded in ``{tmp}.progress`` so an interrupted
    run, including an unexpected shutdown, only fetches the holes.
    """
    chunk_size = _CHUNK_SIZE
    state = resume.load_state(tmp_path)
    done: set[int] = set()
    reusable = (
        resume.parallel_state_matches(state, known_size, chunk_size, n_workers)
        and tmp_path.exists()
        and tmp_path.stat().st_size == known_size
    )
    if reusable:
        done = {int(offset) for offset in (state.get("done") or [])}
        resumed = resume.completed_bytes(done, known_size, chunk_size)
        if resumed:
            log(
                f"    [RESUME] {tmp_path.name}: "
                f"{_fmt_size(resumed)}/{_fmt_size(known_size)} already on disk"
            )
    else:
        resume.clear_resume_files(tmp_path)
        with open(tmp_path, "wb") as fh:
            fh.seek(known_size - 1)
            fh.write(b"\x00")
            resume.fsync_file(fh)
        resume.save_state(
            tmp_path,
            {
                "mode": "parallel",
                "size": known_size,
                "chunk_size": chunk_size,
                "workers": n_workers,
                "done": [],
            },
        )

    received = resume.completed_bytes(done, known_size, chunk_size)
    if progress_cb and received:
        progress_cb(received, known_size)

    pending: asyncio.Queue[int] = asyncio.Queue()
    for offset in resume.all_chunk_offsets(known_size, chunk_size):
        if offset not in done:
            pending.put_nowait(offset)

    write_lock = asyncio.Lock()

    async def _worker():
        nonlocal received
        while True:
            try:
                offset = pending.get_nowait()
            except asyncio.QueueEmpty:
                return
            length = resume.chunk_length(offset, known_size, chunk_size)
            chunk = await _download_one_chunk(
                client, file, offset, length, known_size, dc_id=dc_id
            )
            async with write_lock:
                with open(tmp_path, "r+b") as fh:
                    fh.seek(offset)
                    fh.write(chunk)
                    resume.fsync_file(fh)
                done.add(offset)
                received = resume.completed_bytes(done, known_size, chunk_size)
                resume.save_state(
                    tmp_path,
                    {
                        "mode": "parallel",
                        "size": known_size,
                        "chunk_size": chunk_size,
                        "workers": n_workers,
                        "done": sorted(done),
                    },
                )
                if progress_cb:
                    progress_cb(received, known_size)

    worker_count = min(n_workers, max(1, pending.qsize()))
    if pending.qsize():
        await asyncio.gather(*[_worker() for _ in range(worker_count)])
    return received


async def _download_media(
    client,
    message,
    media_dir: str,
    cfg: dict,
    *,
    subfolder: str | None = None,
    namespace: str | None = None,
) -> tuple[str | None, str | None]:
    """Download message media; return (relative path, media_status).

    media_status is None on success, 'skipped:size' for intentional size
    skips, or 'failed:<reason>' when the download was attempted but failed
    (the repair pass retries those — nothing is ever silently dropped).

    *subfolder* namespaces files that don't belong to the dialog itself
    (e.g. ``resolved/<peer>`` for t.me-linked content) so identical numeric
    message IDs from different chats can never overwrite each other.
    *namespace* (``dialogs/<label>``) isolates non-Saved-Messages dialogs;
    None keeps the legacy Saved-Messages layout.
    """
    media_type = _get_media_type(message)
    if not media_type or media_type == "webpage":
        return None, None

    allowed = cfg.get("media_types", [])
    if media_type not in allowed:
        return None, "skipped:type"

    try:
        source = _resolve_download_source(message)
    except Exception as exc:
        reason = f"failed:{type(exc).__name__}:{exc}"[:200]
        log(f"    [WARN] Failed to resolve media source for msg {message.id}: {exc}")
        return None, reason

    # Check file size limit
    max_mb = cfg.get("max_file_size_mb")
    if max_mb is not None:
        size = source.known_size
        if size is not None and size > max_mb * 1024 * 1024:
            log(f"    [SKIP] Media too large ({size / 1024 / 1024:.1f} MB > {max_mb} MB)")
            return None, "skipped:size"

    date_str = message.date.strftime("%Y-%m") if message.date else "unknown"
    base_dir = Path(media_dir)
    if namespace:
        base_dir = base_dir / namespace
    base_dir = base_dir / (subfolder or media_type)
    dest_dir = base_dir / date_str
    dest_dir.mkdir(parents=True, exist_ok=True)

    # Build a human-readable filename: {message_id}_{name_hint}{ext}
    # Priority: original document filename > message text snippet > media type
    ext = ""
    original_name = ""

    if isinstance(message.media, MessageMediaDocument) and message.media.document:
        for attr in message.media.document.attributes:
            fname = getattr(attr, "file_name", None)
            if fname:
                p = Path(fname)
                original_name = utils.safe_filename(p.stem)
                ext = p.suffix
                break
        if not ext:
            mime = getattr(message.media.document, "mime_type", "")
            ext = mimetypes.guess_extension(mime) or ""
    elif source.ext:
        ext = source.ext

    if not original_name:
        # Fall back to message text snippet
        text = getattr(message, "text", None) or getattr(message, "message", None) or ""
        if text.strip():
            original_name = utils.safe_filename(text.strip(), max_len=48)

    if original_name:
        filename = f"{message.id}_{original_name}{ext}"
    else:
        filename = f"{message.id}{ext}" if ext else str(message.id)
    dest_path = dest_dir / filename
    tmp_path  = dest_dir / f"{message.id}.tmp"

    # Determine known size for progress bar and cache validation
    known_size = source.known_size

    # Return cached file only if it exists and has the expected size
    if dest_path.exists():
        cached_size = dest_path.stat().st_size
        if cached_size > 0 and (known_size is None or cached_size == known_size):
            resume.clear_resume_files(tmp_path)
            return str(dest_path.relative_to(media_dir)), None
        else:
            log(f"    [WARN] Cached file size mismatch for msg {message.id}, re-downloading …")
            dest_path.unlink()

    # Check search_paths — user may have moved files to free up space.
    # Paths under media_dir are normalised to relative form so the DB stays
    # portable across machines; anything else stays absolute.
    def _store_path(candidate: Path) -> str:
        try:
            return str(candidate.relative_to(media_dir))
        except ValueError:
            return str(candidate)

    for search_dir in cfg.get("search_paths", []):
        if subfolder is None:
            for candidate in Path(search_dir).rglob(f"{message.id}_*{ext}"):
                if candidate.is_file():
                    if known_size is None or candidate.stat().st_size == known_size:
                        log(f"    [FOUND] Located in search path: {candidate}")
                        return _store_path(candidate), None
        ns_base = Path(search_dir) / namespace if namespace else Path(search_dir)
        candidate = ns_base / (subfolder or media_type) / date_str / filename
        if candidate.is_file():
            if known_size is None or candidate.stat().st_size == known_size:
                log(f"    [FOUND] Located in search path: {candidate}")
                return _store_path(candidate), None

    await _wait_for_disk_space(media_dir, cfg)

    progress = _make_progress_callback(known_size, filename)

    use_parallel = (
        source.inline_bytes is None
        and known_size is not None
        and known_size >= _PARALLEL_THRESHOLD_MB * 1024 * 1024
    )
    if use_parallel:
        log(f"    ↳ parallel ({_PARALLEL_WORKERS} workers)  [{filename}]")

    attempt = 0
    while True:
        try:
            received = None
            if source.inline_bytes is not None:
                tmp_path.write_bytes(source.inline_bytes)
                received = len(source.inline_bytes)
            elif use_parallel:
                received = await _download_parallel_chunks(
                    client, source.file, tmp_path, known_size, progress,
                    dc_id=getattr(source, "dc_id", None),
                )
            else:
                received = await _download_sequential_resumable(
                    client, source.file, tmp_path, known_size, progress,
                    dc_id=getattr(source, "dc_id", None),
                )
            progress_end()
            _assert_download_complete(tmp_path, known_size, received)
            tmp_path.rename(dest_path)
            resume.clear_resume_files(tmp_path)
            return str(dest_path.relative_to(media_dir)), None
        except (KeyboardInterrupt, asyncio.CancelledError):
            progress_end()
            log("    [RESUME] Partial file kept; the next run will continue from saved chunks.")
            raise
        except FloodWaitError as e:
            progress_end()
            log(f"    [FLOOD] Rate limited, waiting {e.seconds}s …")
            await asyncio.sleep(e.seconds + 1)
        except OSError as e:
            if e.errno in (errno.ENOSPC, errno.EDQUOT):
                progress_end()
                log("    [DISK] Write failed because free space dropped below the reserve. Pausing …")
                await _wait_for_disk_space(media_dir, cfg)
                continue
            progress_end()
            attempt += 1
            wait = min(RETRY_BASE_DELAY * (2 ** (attempt - 1)), RETRY_MAX_DELAY)
            log(f"    [RETRY] Network error on media download (attempt {attempt}): {e}")
            resume_from = _resume_bytes_on_disk(tmp_path, known_size, use_parallel)
            log(f"    [RETRY] Resuming from {_fmt_size(resume_from)} in {wait}s …")
            await asyncio.sleep(wait)
        except _NETWORK_ERRORS as e:
            progress_end()
            attempt += 1
            wait = min(RETRY_BASE_DELAY * (2 ** (attempt - 1)), RETRY_MAX_DELAY)
            log(f"    [RETRY] Network error on media download (attempt {attempt}): {e}")
            resume_from = _resume_bytes_on_disk(tmp_path, known_size, use_parallel)
            log(f"    [RETRY] Resuming from {_fmt_size(resume_from)} in {wait}s …")
            await asyncio.sleep(wait)
        except Exception as exc:
            progress_end()
            if _is_cdn_redirect(exc):
                log(f"    [CDN] File is on a CDN, retrying via download_media …")
                try:
                    received = await _download_via_telethon_media(
                        client, message, tmp_path, progress
                    )
                    progress_end()
                    _assert_download_complete(tmp_path, known_size, received)
                    tmp_path.rename(dest_path)
                    resume.clear_resume_files(tmp_path)
                    return str(dest_path.relative_to(media_dir)), None
                except FloodWaitError as flood:
                    log(f"    [FLOOD] Rate limited, waiting {flood.seconds}s …")
                    await asyncio.sleep(flood.seconds + 1)
                    continue
                except Exception as cdn_exc:
                    exc = cdn_exc
            reason = f"failed:{type(exc).__name__}:{exc}"[:200]
            log(f"    [WARN] Failed to download media for msg {message.id}: {exc}")
            log(f"    [WARN] Marked '{reason}' — the repair pass will retry it next run.")
            return None, reason


async def resolve_and_save(
    client,
    target,
    source_message_id: int,
    link_info: dict,
    cfg: dict,
) -> bool:
    """Fetch the message pointed to by a t.me link and persist it.

    Returns True only if the linked content was actually fetched and stored
    (so the caller can mark the source message resolved honestly). Returns
    False on rate-limit/network errors or failed media downloads — those stay
    unresolved so the repair pass retries them next run. A linked message
    that is definitively gone (deleted / no access) returns True: retrying
    would never succeed.
    """
    if not cfg.get("resolve_tme_links", True):
        return False

    db_path = cfg["db_path"]
    media_dir = cfg["media_dir"]
    peer = link_info["peer"]
    msg_id = link_info["msg_id"]
    url = link_info["url"]

    try:
        msgs = await client.get_messages(peer, ids=msg_id)
        if not msgs:
            log(f"    [WARN] Could not resolve link {url}")
            return True
        linked_msg = msgs if not isinstance(msgs, list) else msgs[0]
        if linked_msg is None:
            log(f"    [WARN] Linked message not found: {url}")
            return True

        peer_label = utils.safe_filename(str(peer), max_len=48) or "unknown"
        subfolder = f"resolved/{peer_label}"
        linked_messages = await _expand_grouped_messages(client, peer, linked_msg, cfg)
        all_ok = True
        for linked_member in linked_messages:
            data = _message_to_dict(linked_member)
            media_type = _get_media_type(linked_member)
            data["media_fingerprint"] = _get_media_fingerprint(linked_member)
            data["media_type"] = media_type

            if cfg.get("download_media") and media_type and media_type != "webpage":
                existing_path = db.get_resolved_media_path(
                    db_path,
                    target.key,
                    source_message_id,
                    str(peer),
                    linked_member.id,
                )
                if existing_path and not cfg.get("skip_missing_media", False):
                    resolved_existing = db.resolve_media_path(
                        media_dir,
                        existing_path,
                        cfg.get("search_paths", []),
                    )
                    if not resolved_existing:
                        existing_path = None
                    else:
                        try:
                            known_size = _resolve_download_source(linked_member).known_size
                            actual = resolved_existing.stat().st_size
                            if actual <= 0 or (known_size is not None and actual != known_size):
                                existing_path = None
                        except Exception:
                            pass
                if not existing_path:
                    existing_path = _get_existing_media_path(
                        db_path,
                        media_dir,
                        cfg,
                        linked_member,
                        target.key,
                        skip_missing=cfg.get("skip_missing_media", False),
                        allow_same_id=False,
                    )
                if existing_path:
                    data["media_path"] = existing_path
                    data["media_status"] = None
                else:
                    path, media_status = await _download_media(
                        client, linked_member, media_dir, cfg,
                        subfolder=subfolder, namespace=target.namespace,
                    )
                    data["media_path"] = path
                    data["media_status"] = media_status
                    if media_type and not data["media_path"] and (media_status or "").startswith("failed"):
                        all_ok = False
            else:
                data["media_path"] = None
                if media_type and media_type != "webpage" and not cfg.get("download_media"):
                    data["media_status"] = "skipped:disabled"
                elif media_type and media_type not in cfg.get("media_types", []):
                    data["media_status"] = "skipped:type"
                else:
                    data["media_status"] = None

            db.save_resolved_message(db_path, target.key, source_message_id, str(peer), data)

        if len(linked_messages) > 1:
            log(
                f"    [LINK] Saved album from {url} "
                f"({len(linked_messages)} grouped messages)"
            )
        else:
            log(f"    [LINK] Saved resolved content from {url}")
        return all_ok

    except FloodWaitError as e:
        log(f"    [FLOOD] Waiting {e.seconds}s for link resolution …")
        await asyncio.sleep(e.seconds + 1)
        return False
    except (KeyboardInterrupt, asyncio.CancelledError):
        raise
    except Exception as exc:
        log(f"    [WARN] Error resolving {url}: {exc}")
        return False


def _coerce_peer(peer: str):
    """Convert a stored peer back to int when it is a numeric channel ID."""
    s = str(peer)
    if s.lstrip("-").isdigit():
        try:
            return int(s)
        except ValueError:
            pass
    return s


def _row_in_download_range(row, date_from, date_to) -> bool:
    stored = None
    try:
        stored = row["date"]
    except (KeyError, IndexError, TypeError):
        stored = None
    return utils.datetime_in_range(utils.parse_stored_datetime(stored), date_from, date_to)


async def repair_incomplete(client, target, cfg: dict, *, date_from=None, date_to=None) -> dict:
    """Retry previously failed media downloads and link resolutions.

    Runs at startup so no file is ever silently skipped: rows marked
    'failed:*' (or left path-less by an older version) are attempted again.
    Intentional skips ('skipped:*') and deleted sources ('gone') are left
    alone. Returns counters for the run summary.
    """
    db_path = cfg["db_path"]
    media_dir = cfg["media_dir"]
    delay = cfg["request_delay_seconds"]
    allowed = cfg.get("media_types", [])
    counts = {"media_repaired": 0, "media_failed": 0, "links_repaired": 0, "links_failed": 0}

    def _single(fetched):
        if isinstance(fetched, list):
            return fetched[0] if fetched else None
        return fetched

    async def _redownload(message, *, subfolder, allow_same_id):
        existing = _get_existing_media_path(
            db_path, media_dir, cfg, message, target.key,
            skip_missing=cfg.get("skip_missing_media", False),
            allow_same_id=allow_same_id,
        )
        if existing:
            return existing, None
        return await _download_media(
            client, message, media_dir, cfg,
            subfolder=subfolder, namespace=target.namespace,
        )

    # --- 1. Failed dialog media ---
    if cfg.get("download_media"):
        pending = [
            row for row in db.get_pending_media(db_path, target.key)
            if _row_in_download_range(row, date_from, date_to)
        ]
        if pending:
            log(f"[REPAIR] Retrying {len(pending)} incomplete media download(s) …")
        for row in pending:
            msg_id = row["message_id"]
            try:
                fetched = _single(await client.get_messages(target.ref, ids=msg_id))
                if fetched is None:
                    db.set_message_media(db_path, target.key, msg_id, None, "gone")
                    log(f"  [REPAIR] msg {msg_id}: source deleted, marked gone.")
                    continue
                await _wait_for_disk_space(media_dir, cfg)
                media_type = _get_media_type(fetched)
                if not media_type or media_type == "webpage" or media_type not in allowed:
                    db.set_message_media(db_path, target.key, msg_id, None, "skipped:type")
                    continue
                path, media_status = await _redownload(fetched, subfolder=None, allow_same_id=True)
                db.set_message_media(db_path, target.key, msg_id, path, media_status)
                if path:
                    counts["media_repaired"] += 1
                    log(f"  [REPAIR] msg {msg_id}: recovered → {path}")
                elif (media_status or "").startswith("failed"):
                    counts["media_failed"] += 1
            except FloodWaitError as e:
                log(f"  [REPAIR] Flood wait {e.seconds}s, pausing repair …")
                await asyncio.sleep(e.seconds + 1)
            except _NETWORK_ERRORS as e:
                log(f"  [REPAIR] Network error ({e}) — stopping repair, main loop continues; next run retries.")
                break
            except (KeyboardInterrupt, asyncio.CancelledError):
                raise
            except Exception as exc:
                log(f"  [REPAIR] msg {msg_id}: still failing ({exc})")
                counts["media_failed"] += 1
            await asyncio.sleep(delay)

        # --- 2. Failed linked-message media ---
        pending_res = (
            [
                row for row in db.get_pending_resolved_media(db_path, target.key)
                if _row_in_download_range(row, date_from, date_to)
            ]
            if cfg.get("resolve_tme_links", True)
            else []
        )
        if pending_res:
            log(f"[REPAIR] Retrying {len(pending_res)} incomplete linked media download(s) …")
        for row in pending_res:
            src, peer_raw, mid = row["source_message_id"], row["peer"], row["message_id"]
            try:
                fetched = _single(await client.get_messages(_coerce_peer(peer_raw), ids=mid))
                if fetched is None:
                    db.set_resolved_media(db_path, target.key, src, peer_raw, mid, None, "gone")
                    continue
                await _wait_for_disk_space(media_dir, cfg)
                media_type = _get_media_type(fetched)
                if not media_type or media_type == "webpage" or media_type not in allowed:
                    db.set_resolved_media(db_path, target.key, src, peer_raw, mid, None, "skipped:type")
                    continue
                peer_label = utils.safe_filename(str(peer_raw), max_len=48) or "unknown"
                path, media_status = await _redownload(
                    fetched, subfolder=f"resolved/{peer_label}", allow_same_id=False
                )
                db.set_resolved_media(db_path, target.key, src, peer_raw, mid, path, media_status)
                if path:
                    counts["media_repaired"] += 1
                elif (media_status or "").startswith("failed"):
                    counts["media_failed"] += 1
            except FloodWaitError as e:
                log(f"  [REPAIR] Flood wait {e.seconds}s, pausing repair …")
                await asyncio.sleep(e.seconds + 1)
            except _NETWORK_ERRORS as e:
                log(f"  [REPAIR] Network error ({e}) — stopping repair.")
                break
            except (KeyboardInterrupt, asyncio.CancelledError):
                raise
            except Exception as exc:
                log(f"  [REPAIR] linked {peer_raw}/{mid}: still failing ({exc})")
                counts["media_failed"] += 1
            await asyncio.sleep(delay)

    # --- 3. Previously unresolved t.me links ---
    if cfg.get("resolve_tme_links", True):
        pending_links = [
            row for row in db.get_unresolved_links(db_path, target.key)
            if _row_in_download_range(row, date_from, date_to)
        ]
        if pending_links:
            log(f"[REPAIR] Re-resolving {len(pending_links)} unresolved link message(s) …")
        for row in pending_links:
            try:
                links = utils.extract_tme_links(row["text"] or "")
                if not links:
                    # Mentions t.me but nothing resolvable (e.g. invite link).
                    db.set_link_resolved(db_path, target.key, row["message_id"], True)
                    continue
                ok = True
                resolved_from_url = None
                for info in links:
                    ok = await resolve_and_save(client, target, row["message_id"], info, cfg) and ok
                    if resolved_from_url is None:
                        resolved_from_url = info["url"]
                    await asyncio.sleep(delay)
                db.set_link_resolved(
                    db_path,
                    target.key,
                    row["message_id"],
                    ok,
                    resolved_from_url,
                )
                if ok:
                    counts["links_repaired"] += 1
                else:
                    counts["links_failed"] += 1
            except FloodWaitError as e:
                log(f"  [REPAIR] Flood wait {e.seconds}s, pausing repair …")
                await asyncio.sleep(e.seconds + 1)
            except _NETWORK_ERRORS as e:
                log(f"  [REPAIR] Network error ({e}) — stopping repair.")
                break
            except (KeyboardInterrupt, asyncio.CancelledError):
                raise
            except Exception as exc:
                log(f"  [REPAIR] links in msg {row['message_id']}: still failing ({exc})")
                counts["links_failed"] += 1
            await asyncio.sleep(delay)

    return counts


async def run_download(
    cfg: dict,
    target,
    *,
    full_scan: bool = False,
    date_from=None,
    date_to=None,
):
    """Download one dialog's full history + media into the shared DB.

    *target* is a make_target() bundle (ref/key/label/namespace) for the
    selected conversation. Saved Messages uses key 'me' and the legacy
    media layout; every other dialog is namespaced under dialogs/<label>.
    """
    db_path = cfg["db_path"]
    media_dir = cfg["media_dir"]
    delay = cfg["request_delay_seconds"]
    min_percent, min_gb = _disk_limits(cfg)
    search_paths = cfg.get("search_paths", [])
    link_tracking = cfg.get("resolve_tme_links", True)
    cursor = db.cursor_key(target.key)

    db.init_db(db_path)
    Path(media_dir).mkdir(parents=True, exist_ok=True)
    _cleanup_tmp_files(media_dir)

    client = _build_client(cfg)
    try:
        await ensure_authorized(client)
    except AuthKeyDuplicatedError:
        client = await _reauthorize_client(client, cfg, startup=True)
    log("[INFO] Connected to Telegram.")
    log(f"[INFO] Target dialog: {target.label} [{target.key}]")

    # --- Check for files moved/deleted off disk ---
    missing_count = db.get_missing_media_count(
        db_path,
        media_dir,
        search_paths,
        peer=target.key,
        include_resolved=link_tracking,
    )
    skip_missing = cfg.get("skip_missing_media", False)
    if missing_count and not skip_missing:
        log(
            f"\n[NOTICE] {missing_count} previously downloaded media file(s) are no longer "
            f"on disk (possibly moved to another machine)."
        )
        skip_missing = await confirm(
            "Skip re-downloading missing files and keep existing DB records?",
            default_yes=False,
        )
        if skip_missing:
            log("  [OK] Missing files will be skipped.")
        else:
            log("  [OK] Missing files will be re-downloaded.")
    elif missing_count and skip_missing:
        log(f"[INFO] {missing_count} media file(s) missing from disk — skipping (skip_missing_media=true).")

    repair_counts = {"media_repaired": 0, "media_failed": 0, "links_repaired": 0, "links_failed": 0}
    total = 0
    reconnect_attempt = 0
    date_from = utils.ensure_utc(date_from)
    date_to = utils.ensure_utc(date_to)
    range_mode = date_from is not None or date_to is not None
    # Range downloads are targeted backfills: keep the incremental cursor intact.
    hold_cursor = full_scan or range_mode
    persisted_resume_id = int(db.get_state(db_path, cursor, 0) or 0)
    session_resume_id = 0 if hold_cursor else persisted_resume_id
    highest_seen_id = persisted_resume_id
    full_scan_completed = False
    if range_mode:
        log(
            f"[INFO] Date range: "
            f"{utils.format_range_bound(date_from, empty='earliest')} → "
            f"{utils.format_range_bound(date_to, empty='latest')} "
            f"(local time; incremental cursor will stay unchanged)"
        )
    try:
        # --- Repair pass: retry anything a previous run failed to fetch ---
        # (inside the outer try so Ctrl+C here still prints the summary and disconnects)
        try:
            repair_counts = await repair_incomplete(
                client, target, cfg, date_from=date_from, date_to=date_to
            )
        except AuthKeyDuplicatedError:
            log()
            client = await _reauthorize_client(client, cfg, startup=False)
            log("[INFO] Connected to Telegram.")
            repair_counts = await repair_incomplete(
                client, target, cfg, date_from=date_from, date_to=date_to
            )
        if repair_counts["media_repaired"] or repair_counts["links_repaired"]:
            log(
                f"[REPAIR] Recovered {repair_counts['media_repaired']} media file(s), "
                f"{repair_counts['links_repaired']} link(s)."
            )

        while True:
            try:
                # Reconnect if client dropped
                if not client.is_connected():
                    log("[RECONNECT] Connecting to Telegram …")
                    await client.connect()

                # Read fresh resume cursor (updated after every message)
                min_id = session_resume_id if hold_cursor else int(
                    db.get_state(db_path, cursor, 0) or 0
                )
                if range_mode:
                    if min_id:
                        log(
                            f"[INFO] Date-range scan of '{target.label}' "
                            f"resuming in-memory from message ID > {min_id}"
                        )
                    else:
                        log(
                            f"[INFO] Date-range scan of '{target.label}' "
                            f"from the oldest message in range."
                        )
                elif full_scan:
                    if min_id:
                        log(f"[INFO] Full scan of '{target.label}' resuming in-memory from message ID > {min_id}")
                    else:
                        log(f"[INFO] Full scan enabled — scanning '{target.label}' from the oldest message.")
                elif min_id:
                    log(f"[INFO] Resuming '{target.label}' from message ID > {min_id}")
                else:
                    log(f"[INFO] Starting '{target.label}' from the oldest message.")

                iter_kwargs = {
                    "reverse": True,
                    "min_id": min_id,
                    "limit": None,
                }
                if date_from is not None and not min_id:
                    # reverse=True makes offset_date exclusive and inverted:
                    # start slightly before the inclusive lower bound.
                    iter_kwargs["offset_date"] = date_from - timedelta(seconds=1)

                async for message in client.iter_messages(
                    target.ref,
                    **iter_kwargs,
                ):
                    msg_dt = utils.ensure_utc(getattr(message, "date", None))
                    if date_from and msg_dt and msg_dt < date_from:
                        continue
                    if date_to and msg_dt and msg_dt > date_to:
                        break
                    # --- Disk space gate every 50 messages ---
                    # Low disk pauses (polling every minute) instead of
                    # stopping: downloads resume automatically once space
                    # is freed, with no manual rerun needed.
                    if total % 50 == 0:
                        if not _disk_space_ok(media_dir, cfg):
                            log(
                                f"\n[DISK] Disk space too low: "
                                f"{utils.disk_space_summary(media_dir, min_percent, min_gb)}. Pausing …"
                            )
                            await _wait_for_disk_space(media_dir, cfg)
                            log("[DISK] Space freed, resuming …")
                        if total % 500 == 0 and total > 0:
                            log(
                                f"[INFO] {total} messages processed, "
                                f"{utils.free_space_gb(media_dir):.1f} GB free …"
                            )

                    # Skip service messages (user joined, call ended, etc.)
                    # but still advance the resume cursor past them, or every
                    # run would re-scan the same trailing range.
                    if isinstance(message, MessageService):
                        highest_seen_id = max(highest_seen_id, message.id)
                        if hold_cursor:
                            session_resume_id = message.id
                        else:
                            db.set_state(db_path, cursor, str(message.id))
                        continue

                    highest_seen_id = max(highest_seen_id, message.id)
                    data = _message_to_dict(message)
                    media_type = _get_media_type(message)
                    data["media_fingerprint"] = _get_media_fingerprint(message)
                    date_str = message.date.strftime("%Y-%m-%d") if message.date else "?"
                    log(message_progress_line(total + 1, message.id, date_str, media_type))
                    status(
                        phase="download",
                        processed=total + 1,
                        message_id=message.id,
                        media_type=media_type or "text",
                    )
                    data["media_type"] = media_type
                    data["is_link_resolved"] = False
                    data["resolved_from_url"] = None

                    # --- Download media ---
                    # Every outcome is recorded in media_status so the repair
                    # pass can retry real failures. Intentional skips get an
                    # explicit 'skipped:*' status and are never retried.
                    if cfg.get("download_media") and media_type and media_type != "webpage":
                        existing_path = _get_existing_media_path(
                            db_path,
                            media_dir,
                            cfg,
                            message,
                            target.key,
                            skip_missing=skip_missing,
                        )
                        if existing_path:
                            data["media_path"] = existing_path
                            data["media_status"] = None
                        else:
                            path, media_status = await _download_media(
                                client, message, media_dir, cfg,
                                namespace=target.namespace,
                            )
                            data["media_path"] = path
                            data["media_status"] = media_status
                    else:
                        data["media_path"] = None
                        if media_type and media_type != "webpage" and not cfg.get("download_media"):
                            data["media_status"] = "skipped:disabled"
                        elif media_type and media_type not in cfg.get("media_types", []):
                            data["media_status"] = "skipped:type"
                        else:
                            data["media_status"] = None

                    tme_links = _extract_message_links(message) if link_tracking else []
                    if tme_links:
                        data["resolved_from_url"] = tme_links[0]["url"]
                        links_ok = True
                        for link_info in tme_links:
                            ok = await resolve_and_save(
                                client, target, message.id, link_info, cfg
                            )
                            links_ok = links_ok and ok
                            await asyncio.sleep(delay)
                        data["is_link_resolved"] = links_ok

                    if hold_cursor:
                        db.save_message(
                            db_path,
                            target.key,
                            data,
                            preserve_link_state=not link_tracking,
                        )
                        session_resume_id = message.id
                    else:
                        db.save_message_and_advance(
                            db_path,
                            target.key,
                            data,
                            message.id,
                            preserve_link_state=not link_tracking,
                        )
                    total += 1
                    reconnect_attempt = 0  # reset backoff on any success
                    await asyncio.sleep(delay)

                # iter_messages exhausted — all messages downloaded
                if full_scan and not range_mode:
                    db.set_state(db_path, cursor, str(highest_seen_id))
                    full_scan_completed = True
                elif range_mode:
                    full_scan_completed = True
                break

            except (KeyboardInterrupt, asyncio.CancelledError):
                raise  # let outer handler print summary

            except AuthKeyDuplicatedError:
                log()
                client = await _reauthorize_client(client, cfg, startup=False)
                reconnect_attempt = 0
                log("[INFO] Connected to Telegram.")

            except FloodWaitError as e:
                log(f"\n[FLOOD] Rate limited, waiting {e.seconds}s …")
                await asyncio.sleep(e.seconds + 1)

            except _NETWORK_ERRORS as e:
                reconnect_attempt += 1
                if MAX_RETRIES and reconnect_attempt > MAX_RETRIES:
                    log(f"\n[ERROR] Network error after {MAX_RETRIES} retries: {e}")
                    return
                wait = min(RETRY_BASE_DELAY * (2 ** (reconnect_attempt - 1)), RETRY_MAX_DELAY)
                log(f"\n[RECONNECT] Network error (attempt {reconnect_attempt}): {e}")
                log(f"[RECONNECT] Waiting {wait}s then reconnecting …")
                await asyncio.sleep(wait)

            except Exception as e:
                # Also catch Telethon-specific disconnect errors by class name
                ename = type(e).__name__
                if any(k in ename for k in ("Disconnect", "Connection", "Network", "Timeout")):
                    reconnect_attempt += 1
                    wait = min(RETRY_BASE_DELAY * (2 ** (reconnect_attempt - 1)), RETRY_MAX_DELAY)
                    log(f"\n[RECONNECT] {ename} (attempt {reconnect_attempt}), waiting {wait}s …")
                    await asyncio.sleep(wait)
                else:
                    raise

    except (KeyboardInterrupt, asyncio.CancelledError):
        if hold_cursor:
            log(
                "\n[INFO] Interrupted. Backfilled messages were kept, "
                "but the incremental resume cursor was not advanced."
            )
        else:
            log("\n[INFO] Interrupted. Progress saved (last message ID stored).")
    finally:
        if hold_cursor and not full_scan_completed:
            log(
                "\n[INFO] Scan interrupted before completion. "
                "Existing resume cursor was left unchanged."
            )
        stats = db.get_stats(db_path, target.key)
        if link_tracking:
            log(
                f"\n[DONE] Session summary for '{target.label}' [{target.key}]:\n"
                f"  Messages in DB   : {stats['total_messages']}\n"
                f"  With media       : {stats['with_media']}\n"
                f"  Links resolved   : {stats['link_resolved']}\n"
                f"  Linked messages  : {stats['resolved_linked_messages']}\n"
                f"  This run saved   : {total}\n"
                f"  Repaired media   : {repair_counts['media_repaired']}\n"
                f"  Repaired links   : {repair_counts['links_repaired']}\n"
                f"  Still failing    : {stats['pending_media']} media, "
                f"{stats['unresolved_links']} links"
            )
        else:
            log(
                f"\n[DONE] Session summary for '{target.label}' [{target.key}]:\n"
                f"  Messages in DB   : {stats['total_messages']}\n"
                f"  With media       : {stats['with_media']}\n"
                f"  Linked messages  : {stats['resolved_linked_messages']}\n"
                f"  This run saved   : {total}\n"
                f"  Repaired media   : {repair_counts['media_repaired']}\n"
                f"  Link tracking    : disabled"
            )
        await client.disconnect()
