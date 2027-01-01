#!/usr/bin/env python3
"""tg-down — Telegram dialog archiver.

Interactive runs open a Textual TUI. ``--peer`` / ``--from`` / ``--to``
skip the matching setup screens and enter the running dashboard directly.
A non-TTY invocation with ``--peer`` falls back to plain-text logs.
"""

import argparse
import asyncio
import sys

from dialogs import dump_dialogs, load_dialogs
from downloader import (
    _build_client,
    _reauthorize_client,
    ensure_authorized,
    make_target,
    run_download,
)
from picker import entity_name
from reporter import PRINT_REPORTER, log, reporter_scope
from telethon.errors import AuthKeyDuplicatedError
from tui_app import run_tui
from utils import (
    check_disk_space,
    disk_space_summary,
    format_range_bound,
    load_config,
    parse_user_datetime,
)


def _parse_args():
    parser = argparse.ArgumentParser(description="Download a Telegram dialog's full history and media.")
    parser.add_argument(
        "--full-scan",
        action="store_true",
        help="Scan history from the oldest message and backfill any DB/media gaps.",
    )
    parser.add_argument(
        "--env",
        default=".env",
        help="Path to the environment config file (default: .env).",
    )
    parser.add_argument(
        "--peer",
        default=None,
        help="Skip the picker: username, phone, numeric ID, or 'me' for Saved Messages.",
    )
    parser.add_argument(
        "--from",
        dest="date_from",
        default=None,
        help="Inclusive start time in local timezone: YYYY-MM-DD or YYYY-MM-DD HH:MM[:SS].",
    )
    parser.add_argument(
        "--to",
        dest="date_to",
        default=None,
        help="Inclusive end time in local timezone: YYYY-MM-DD or YYYY-MM-DD HH:MM[:SS]. "
             "Date-only values include the whole day.",
    )
    parser.add_argument(
        "--debug-dialogs",
        nargs="?",
        const=True,
        default=None,
        help="Dump all loaded dialogs (numbered, one per line) to a file for "
             "diagnosis. Optional path; defaults to DEBUG_DIALOGS_FILE or "
             "./dialogs_debug.txt.",
    )
    return parser.parse_args()


def _debug_path(args, cfg) -> str | None:
    debug_path = cfg.get("debug_dialogs_file")
    if args.debug_dialogs is True:
        return debug_path or "./dialogs_debug.txt"
    if isinstance(args.debug_dialogs, str):
        return args.debug_dialogs
    return debug_path


def _wants_tui() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


async def _plain_connect(cfg):
    client = _build_client(cfg)
    try:
        await ensure_authorized(client)
    except AuthKeyDuplicatedError:
        client = await _reauthorize_client(client, cfg, startup=True)
    return client


async def _plain_select(client, peer_arg, debug_path=None):
    if peer_arg.strip().lower() == "me":
        return make_target("me")
    if peer_arg:
        entity = await client.get_entity(peer_arg)
        return make_target(entity, name=entity_name(entity))
    dialogs, origins = await load_dialogs(client)
    if debug_path:
        dump_dialogs(debug_path, dialogs, origins)
    raise RuntimeError("Interactive dialog selection requires a TTY. Pass --peer.")


async def _plain_run(args, cfg, debug_path) -> None:
    media_dir = cfg["media_dir"]
    min_gb = cfg["min_free_space_gb"]
    min_percent = cfg["min_free_space_percent"]

    log("[CHECK] Verifying disk space …")
    if not check_disk_space(media_dir, min_percent, min_gb):
        log(
            f"[WARN] Not enough free disk space "
            f"({disk_space_summary(media_dir, min_percent, min_gb)}). "
            f"Waiting for cleanup — download starts automatically."
        )
        while not check_disk_space(media_dir, min_percent, min_gb):
            await asyncio.sleep(60)
    log(f"[OK]    {disk_space_summary(media_dir, min_percent, min_gb)} on '{media_dir}'.")

    if not args.peer:
        log("[ERROR] Interactive TUI requires a terminal; pass --peer for non-interactive runs.")
        return

    client = await _plain_connect(cfg)
    try:
        target = await _plain_select(client, args.peer, debug_path)
    finally:
        await client.disconnect()

    date_from = parse_user_datetime(args.date_from, end_of_day=False)
    date_to = parse_user_datetime(args.date_to, end_of_day=True)
    if date_from and date_to and date_from > date_to:
        log("[ERROR] --from is later than --to.")
        return
    if date_from or date_to:
        log(
            "[RANGE] "
            f"{format_range_bound(date_from, empty='最早')} → "
            f"{format_range_bound(date_to, empty='最新')}"
        )
    await run_download(
        cfg,
        target,
        full_scan=args.full_scan,
        date_from=date_from,
        date_to=date_to,
    )


def main():
    args = _parse_args()
    cfg = load_config(args.env)
    debug_path = _debug_path(args, cfg)

    if _wants_tui():
        run_tui(args, cfg, debug_path)
        return

    try:
        with reporter_scope(PRINT_REPORTER):
            asyncio.run(_plain_run(args, cfg, debug_path))
    except KeyboardInterrupt:
        print("\n[INFO] Aborted by user.")


if __name__ == "__main__":
    main()
