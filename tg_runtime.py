"""Dedicated asyncio loop for Telethon.

Textual's real terminal driver and Telethon cannot share one event loop:
MTProto connects, then the server closes the socket after reading 0 bytes.
Running Telegram I/O on a background thread with its own loop avoids that
conflict while the TUI stays on the main thread.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Awaitable, Callable
from typing import TypeVar

from reporter import Reporter, reporter_scope

T = TypeVar("T")


class TelegramRuntime:
    def __init__(self) -> None:
        self.loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._started = threading.Event()

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._thread_main,
            name="tg-runtime",
            daemon=True,
        )
        self._thread.start()
        if not self._started.wait(5):
            raise RuntimeError("Telegram runtime thread failed to start.")

    def _thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self.loop = loop
        self._started.set()
        loop.run_forever()
        pending = asyncio.all_tasks(loop)
        for task in pending:
            task.cancel()
        if pending:
            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        loop.close()

    async def run(
        self,
        factory: Callable[[], Awaitable[T]],
        reporter: Reporter | None = None,
    ) -> T:
        """Schedule *factory()* on the Telegram loop and await it from the caller loop."""
        if self.loop is None:
            raise RuntimeError("Telegram runtime is not started.")

        async def _wrapped() -> T:
            if reporter is None:
                return await factory()
            with reporter_scope(reporter):
                return await factory()

        future = asyncio.run_coroutine_threadsafe(_wrapped(), self.loop)
        try:
            return await asyncio.wrap_future(future)
        except asyncio.CancelledError:
            future.cancel()
            raise

    def stop(self) -> None:
        loop = self.loop
        thread = self._thread
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(loop.stop)
        if thread is not None:
            thread.join(timeout=3)
        self._thread = None
        self.loop = None
        self._started.clear()
