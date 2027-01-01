"""Dialog list loading and merge helpers used by the TUI and CLI."""

from __future__ import annotations

from pathlib import Path

from telethon.errors import FloodWaitError
from telethon.tl import functions

from downloader import peer_key_of
from picker import format_dialog_line
from reporter import log


async def fetch_round(client, label: str, attempts: int, **kwargs):
    """Fetch one dialog list (main / archived / folder), waiting out FloodWaits."""
    import asyncio

    for attempt in range(1, attempts + 1):
        try:
            return await client.get_dialogs(**kwargs)
        except FloodWaitError as e:
            log(
                f"[PICK] Rate limited while listing dialogs ({label}), "
                f"waiting {e.seconds}s … (attempt {attempt}/{attempts})"
            )
            await asyncio.sleep(e.seconds + 1)
    log(f"[ERROR] Giving up on dialog list '{label}' after rate-limit retries.")
    return []


def dialog_dedup_key(dialog) -> str:
    try:
        return peer_key_of(getattr(dialog, "entity", None))
    except Exception:
        return f"raw:{getattr(dialog, 'id', '?')}"


def merge_dialog_rounds(rounds: list) -> tuple:
    """Merge [(label, dialogs)] into (unique dialogs, {peer_key: [labels]}).

    Pure function (no network) so it can be unit-tested.
    """
    merged, origins = [], {}
    for label, dialogs in rounds:
        for dialog in dialogs or []:
            key = dialog_dedup_key(dialog)
            if key in origins:
                origins[key].append(label)
            else:
                origins[key] = [label]
                merged.append(dialog)
    return merged, origins


async def load_dialogs(client, attempts: int = 4):
    """Fetch main + archived + custom-folder dialog lists and merge them."""
    rounds = [("main", await fetch_round(client, "main", attempts))]
    rounds.append(("archived", await fetch_round(client, "archived", attempts, archived=True)))
    try:
        filters = await client(functions.messages.GetDialogFiltersRequest())
        for dialog_filter in getattr(filters, "filters", []) or []:
            fid = getattr(dialog_filter, "id", None)
            if isinstance(fid, int) and fid not in (0, 1):
                rounds.append((
                    f"folder:{fid}",
                    await fetch_round(client, f"folder:{fid}", attempts, folder=fid),
                ))
    except Exception as exc:
        log(f"[PICK] Could not list custom folders ({exc}); continuing.")
    merged, origins = merge_dialog_rounds(rounds)
    counts = ", ".join(f"{label}={len(dl or [])}" for label, dl in rounds)
    log(f"[PICK] Loaded {len(merged)} unique dialogs ({counts}).")
    return merged, origins


def dump_dialogs(path: str, dialogs, origins: dict) -> None:
    """Write every loaded dialog to *path*, numbered, one per line."""
    lines = []
    for i, dialog in enumerate(dialogs, 1):
        key = dialog_dedup_key(dialog)
        src = "+".join(origins.get(key, ["?"]))
        lines.append(format_dialog_line(i, dialog, key, src))
    target = Path(path)
    if target.parent != Path("."):
        target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    log(f"[DEBUG] Wrote {len(lines)} dialogs to {path}")
