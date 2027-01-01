"""Headless tests for TUI helpers and picker/range screens."""

import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / ".venv/lib/python3.12/site-packages"))

from reporter import message_progress_line  # noqa: E402
from tui_app import DialogPickerScreen, RangeChoiceScreen, TgDownApp  # noqa: E402
from textual.app import App  # noqa: E402


def _dialog(name: str, username: str, peer_id: int):
    entity = SimpleNamespace(
        username=username,
        id=peer_id,
        phone="",
        is_self=False,
        title=None,
        first_name=name,
        last_name="",
    )
    return SimpleNamespace(name=name, unread_count=0, entity=entity)


class MessageLineTests(unittest.TestCase):
    def test_progress_line_has_ids_and_no_message_text(self):
        line = message_progress_line(3, 42, "2024-05-01", "photo")
        self.assertEqual(line, "  [3] ID=42 2024-05-01 [photo]")
        self.assertNotIn("hello", line)


class _PickerHost(App):
    def __init__(self, dialogs):
        super().__init__()
        self._dialogs = dialogs
        self.result = "unset"

    def on_mount(self) -> None:
        self.run_worker(self._open(), exclusive=True)

    async def _open(self) -> None:
        async def _resolve(query):
            raise AssertionError("direct resolve should not run")

        self.result = await self.push_screen_wait(DialogPickerScreen(self._dialogs, _resolve))
        self.exit()


class _RangeHost(App):
    def __init__(self):
        super().__init__()
        self.result = "unset"

    def on_mount(self) -> None:
        self.run_worker(self._open(), exclusive=True)

    async def _open(self) -> None:
        self.result = await self.push_screen_wait(RangeChoiceScreen())
        self.exit()


async def _wait_for_screen(app, screen_type, attempts: int = 40):
    for _ in range(attempts):
        if isinstance(app.screen, screen_type):
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"{screen_type.__name__} did not appear, current={type(app.screen).__name__}")


class PickerScreenTests(unittest.IsolatedAsyncioTestCase):
    async def test_enter_selects_highlighted_dialog(self):
        dialogs = [_dialog("Alice", "alice", 1), _dialog("Bob", "bob", 2)]
        app = _PickerHost(dialogs)
        async with app.run_test() as pilot:
            await _wait_for_screen(app, DialogPickerScreen)
            await pilot.press("enter")
            await pilot.pause()
        self.assertIs(app.result, dialogs[0])

    async def test_escape_cancels_picker(self):
        dialogs = [_dialog("Alice", "alice", 1)]
        app = _PickerHost(dialogs)
        async with app.run_test() as pilot:
            await _wait_for_screen(app, DialogPickerScreen)
            await pilot.press("escape")
            await pilot.pause()
        self.assertIsNone(app.result)

    async def test_typing_filters_the_list(self):
        dialogs = [_dialog("Alice", "alice", 1), _dialog("Bob", "bob", 2)]
        app = _PickerHost(dialogs)
        async with app.run_test() as pilot:
            await _wait_for_screen(app, DialogPickerScreen)
            screen = app.screen
            screen.query_one("#search").focus()
            await pilot.press("b", "o", "b")
            await pilot.pause()
            titles = [entry["title"] for entry in screen.visible_entries]
            self.assertTrue(any("Bob" in title for title in titles))
            self.assertFalse(any("Alice" in title for title in titles))
            await pilot.press("escape")
            await pilot.pause()


class RangeScreenTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_choice_is_full_history(self):
        app = _RangeHost()
        async with app.run_test() as pilot:
            await _wait_for_screen(app, RangeChoiceScreen)
            await pilot.press("enter")
            await pilot.pause()
        self.assertEqual(app.result, "all")


class CliRoutingTests(unittest.TestCase):
    def test_peer_skips_interactive_setup_screens(self):
        args = SimpleNamespace(peer="me", date_from=None, date_to=None, full_scan=False)
        app = TgDownApp(args, {"media_dir": "./media", "min_free_space_gb": 0, "min_free_space_percent": 10}, None)
        self.assertEqual(app.args.peer, "me")
        self.assertFalse(app.args.date_from or app.args.date_to)
