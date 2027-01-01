"""Output / prompt adapter for tg-down.

The downloader never talks to stdout or stdin directly. A reporter
receives log lines, file-progress ticks, status fields, and interactive
prompts so the same pipeline can drive either a Textual TUI or a plain
text fallback (tests / non-TTY).
"""

from __future__ import annotations

import asyncio
import contextvars
import sys
from typing import Any, Protocol


class Reporter(Protocol):
    def log(self, message: str) -> None: ...

    def status(self, **fields: Any) -> None: ...

    def progress(
        self,
        received: int,
        total: int | None,
        speed: float,
        filename: str,
    ) -> None: ...

    def progress_end(self) -> None: ...

    async def confirm(self, message: str, *, default_yes: bool = False) -> bool: ...

    async def prompt(self, message: str, *, password: bool = False) -> str: ...


_current: contextvars.ContextVar[Reporter | None] = contextvars.ContextVar(
    "tg_down_reporter", default=None
)


def get_reporter() -> Reporter:
    reporter = _current.get()
    if reporter is None:
        return PRINT_REPORTER
    return reporter


def log(message: str) -> None:
    get_reporter().log(message)


def status(**fields: Any) -> None:
    get_reporter().status(**fields)


def progress(
    received: int,
    total: int | None,
    speed: float,
    filename: str,
) -> None:
    get_reporter().progress(received, total, speed, filename)


def progress_end() -> None:
    get_reporter().progress_end()


async def confirm(message: str, *, default_yes: bool = False) -> bool:
    return await get_reporter().confirm(message, default_yes=default_yes)


async def prompt(message: str, *, password: bool = False) -> str:
    return await get_reporter().prompt(message, password=password)


class reporter_scope:
    """Bind *reporter* for the current context (and nested awaits)."""

    def __init__(self, reporter: Reporter):
        self.reporter = reporter
        self._token = None

    def __enter__(self) -> Reporter:
        self._token = _current.set(self.reporter)
        return self.reporter

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._token is not None:
            _current.reset(self._token)
            self._token = None


class PrintReporter:
    """Plain-text reporter used by unit tests and non-interactive runs."""

    def log(self, message: str) -> None:
        print(message, flush=True)

    def status(self, **fields: Any) -> None:
        return

    def progress(
        self,
        received: int,
        total: int | None,
        speed: float,
        filename: str,
    ) -> None:
        size_total = total or 0
        speed_str = _fmt_speed(speed)
        if size_total:
            pct = received / size_total * 100
            done = int(pct / 5)
            bar = "█" * done + "░" * (20 - done)
            line = (
                f"    ↳ {bar} {pct:5.1f}%  "
                f"{_fmt_bytes(received)}/{_fmt_bytes(size_total)}  "
                f"{speed_str}  [{filename}]"
            )
        else:
            line = (
                f"    ↳ {_fmt_bytes(received)} downloaded  "
                f"{speed_str}  [{filename}]"
            )
        width = 120
        try:
            import shutil

            width = min(120, shutil.get_terminal_size(fallback=(120, 24)).columns)
        except Exception:
            pass
        sys.stdout.write("\r" + line[:width].ljust(width))
        sys.stdout.flush()

    def progress_end(self) -> None:
        sys.stdout.write("\n")
        sys.stdout.flush()

    async def confirm(self, message: str, *, default_yes: bool = False) -> bool:
        suffix = "[Y/n]" if default_yes else "[y/N]"
        raw = await asyncio.to_thread(input, f"{message} {suffix}: ")
        answer = (raw or "").strip().lower()
        if not answer:
            return default_yes
        return answer in ("y", "yes")

    async def prompt(self, message: str, *, password: bool = False) -> str:
        if password:
            import getpass

            return await asyncio.to_thread(getpass.getpass, message)
        return await asyncio.to_thread(input, message)


def _fmt_bytes(n: int) -> str:
    value = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024:
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def _fmt_speed(speed: float) -> str:
    if speed <= 0:
        return "-- B/s"
    return f"{_fmt_bytes(int(speed))}/s"


PRINT_REPORTER = PrintReporter()


def message_progress_line(index: int, message_id: int, date_str: str, media_type: str | None) -> str:
    """Status line for one archived message. Never includes message text."""
    return f"  [{index}] ID={message_id} {date_str} [{media_type or 'text'}]"
