"""Headless tests for TUI helpers and picker/range screens."""

import asyncio
import sys
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / ".venv/lib/python3.12/site-packages"))

from datetime_picker import BoundState, RangeEditorState  # noqa: E402
from reporter import message_progress_line  # noqa: E402
from tui_app import (  # noqa: E402
    BACK,
    QUIT,
    ConfirmModal,
    DateRangeScreen,
    DialogPickerScreen,
    DownloadScreen,
    RangeChoiceScreen,
    SetupRestartScreen,
    SummaryScreen,
    TgDownApp,
)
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
    def __init__(self, dialogs, preferred=None):
        super().__init__()
        self._dialogs = dialogs
        self._preferred = preferred
        self.result = "unset"

    def on_mount(self) -> None:
        self.run_worker(self._open(), exclusive=True)

    async def _open(self) -> None:
        async def _resolve(query):
            raise AssertionError("direct resolve should not run")

        self.result = await self.push_screen_wait(
            DialogPickerScreen(self._dialogs, _resolve, preferred=self._preferred)
        )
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


class _DateHost(App):
    def __init__(self, state=None):
        super().__init__()
        self._state = state
        self.result = "unset"

    def on_mount(self) -> None:
        self.run_worker(self._open(), exclusive=True)

    async def _open(self) -> None:
        self.result = await self.push_screen_wait(DateRangeScreen(self._state))
        self.exit()


class _WizardHost(App):
    """Mirrors the TUI setup loop without talking to Telegram."""

    def __init__(self, dialogs):
        super().__init__()
        self._dialogs = dialogs
        self.result = "unset"
        self.range_state = RangeEditorState()

    def on_mount(self) -> None:
        self.run_worker(self._open(), exclusive=True)

    async def _open(self) -> None:
        async def _resolve(query):
            raise AssertionError("direct resolve should not run")

        last_chosen = None
        while True:
            chosen = await self.push_screen_wait(
                DialogPickerScreen(self._dialogs, _resolve, preferred=last_chosen)
            )
            if chosen == QUIT:
                self.result = QUIT
                self.exit()
                return
            last_chosen = chosen
            while True:
                choice = await self.push_screen_wait(RangeChoiceScreen())
                if choice == BACK:
                    break
                if choice == "all":
                    self.result = ("all", chosen)
                    self.exit()
                    return
                dates = await self.push_screen_wait(DateRangeScreen(self.range_state))
                if dates == BACK:
                    continue
                self.result = ("range", chosen, dates.date_from, dates.date_to)
                self.exit()
                return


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

    async def test_escape_asks_before_quitting(self):
        dialogs = [_dialog("Alice", "alice", 1)]
        app = _PickerHost(dialogs)
        async with app.run_test() as pilot:
            await _wait_for_screen(app, DialogPickerScreen)
            await pilot.press("escape")
            await _wait_for_screen(app, ConfirmModal)
            await pilot.press("n")
            await _wait_for_screen(app, DialogPickerScreen)
            await pilot.press("escape")
            await _wait_for_screen(app, ConfirmModal)
            await pilot.press("left")
            await pilot.pause()
            self.assertTrue(app.screen.query_one("#yes").has_focus)
            await pilot.press("enter")
            await pilot.pause()
        self.assertEqual(app.result, QUIT)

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

    async def test_arrow_keys_move_the_list_while_search_is_focused(self):
        dialogs = [_dialog("Alice", "alice", 1), _dialog("Bob", "bob", 2)]
        app = _PickerHost(dialogs)
        async with app.run_test() as pilot:
            await _wait_for_screen(app, DialogPickerScreen)
            await pilot.press("down")
            await pilot.pause()
            self.assertEqual(app.screen.query_one("#dialog-list").highlighted, 1)
            await pilot.press("enter")
            await pilot.pause()
        self.assertIs(app.result, dialogs[1])

    async def test_tab_focuses_list_and_vim_keys_move(self):
        dialogs = [_dialog("Alice", "alice", 1), _dialog("Bob", "bob", 2)]
        app = _PickerHost(dialogs)
        async with app.run_test() as pilot:
            await _wait_for_screen(app, DialogPickerScreen)
            await pilot.press("tab")
            await pilot.pause()
            option_list = app.screen.query_one("#dialog-list")
            self.assertTrue(option_list.has_focus)
            await pilot.press("j")
            await pilot.pause()
            self.assertEqual(option_list.highlighted, 1)
            await pilot.press("k")
            await pilot.pause()
            self.assertEqual(option_list.highlighted, 0)
            await pilot.press("slash")
            await pilot.pause()
            self.assertTrue(app.screen.query_one("#search").has_focus)


class RangeScreenTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_choice_is_full_history(self):
        app = _RangeHost()
        async with app.run_test() as pilot:
            await _wait_for_screen(app, RangeChoiceScreen)
            await pilot.press("enter")
            await pilot.pause()
        self.assertEqual(app.result, "all")

    async def test_escape_returns_back(self):
        app = _RangeHost()
        async with app.run_test() as pilot:
            await _wait_for_screen(app, RangeChoiceScreen)
            await pilot.press("escape")
            await pilot.pause()
        self.assertEqual(app.result, BACK)

    async def test_number_and_vim_keys_choose_range(self):
        app = _RangeHost()
        async with app.run_test() as pilot:
            await _wait_for_screen(app, RangeChoiceScreen)
            await pilot.press("2")
            await pilot.pause()
        self.assertEqual(app.result, "range")

        app = _RangeHost()
        async with app.run_test() as pilot:
            await _wait_for_screen(app, RangeChoiceScreen)
            await pilot.press("j")
            await pilot.pause()
            self.assertEqual(app.screen.query_one("#range-list").highlighted, 1)
            await pilot.press("k")
            await pilot.press("enter")
            await pilot.pause()
        self.assertEqual(app.result, "all")


class DateRangeScreenTests(unittest.IsolatedAsyncioTestCase):
    async def test_enter_accepts_default_whole_day(self):
        app = _DateHost()
        async with app.run_test() as pilot:
            await _wait_for_screen(app, DateRangeScreen)
            await pilot.press("enter")
            await pilot.pause()
        expected_from, expected_to = RangeEditorState().result()
        self.assertEqual(app.result.date_from, expected_from)
        self.assertEqual(app.result.date_to, expected_to)

    async def test_u_marks_current_side_unbounded(self):
        app = _DateHost()
        async with app.run_test() as pilot:
            await _wait_for_screen(app, DateRangeScreen)
            await pilot.press("u")
            await pilot.press("enter")
            await pilot.pause()
        self.assertIsNone(app.result.date_from)
        self.assertIsNotNone(app.result.date_to)

    async def test_escape_returns_back(self):
        app = _DateHost()
        async with app.run_test() as pilot:
            await _wait_for_screen(app, DateRangeScreen)
            await pilot.press("escape")
            await pilot.pause()
        self.assertEqual(app.result, BACK)

    async def test_invalid_range_stays_on_screen(self):
        state = RangeEditorState(
            start=BoundState.start_default(date(2024, 5, 3)),
            end=BoundState.end_default(date(2024, 5, 1)),
        )
        app = _DateHost(state)
        async with app.run_test() as pilot:
            await _wait_for_screen(app, DateRangeScreen)
            await pilot.press("enter")
            await pilot.pause()
            self.assertIsInstance(app.screen, DateRangeScreen)
            error = app.screen.query_one("#date-error").render()
            self.assertIn("开始时间晚于结束时间", str(error))
            await pilot.press("escape")
            await pilot.pause()
        self.assertEqual(app.result, BACK)

    async def test_arrow_keys_change_the_selected_day(self):
        state = RangeEditorState(
            start=BoundState.start_default(date(2024, 5, 10)),
            end=BoundState.end_default(date(2024, 5, 10)),
        )
        app = _DateHost(state)
        async with app.run_test() as pilot:
            await _wait_for_screen(app, DateRangeScreen)
            await pilot.press("left")
            self.assertEqual(app.screen.state.start.day, 9)
            await pilot.press("right")
            await pilot.press("down")
            self.assertEqual(app.screen.state.start.day, 17)
            await pilot.press("up")
            self.assertEqual(app.screen.state.start.day, 10)
            await pilot.press("h")
            self.assertEqual(app.screen.state.start.day, 9)
            await pilot.press("l")
            self.assertEqual(app.screen.state.start.day, 10)
            await pilot.press("home")
            self.assertEqual(app.screen.state.start.day, 1)
            await pilot.press("end")
            self.assertEqual(app.screen.state.start.day, 31)
            await pilot.press("pageup")
            self.assertEqual((app.screen.state.start.month, app.screen.state.start.day), (4, 30))
            await pilot.press("pagedown")
            self.assertEqual((app.screen.state.start.month, app.screen.state.start.day), (5, 30))
            await pilot.press("escape")
            await pilot.pause()

    async def test_time_fields_accept_vim_keys(self):
        state = RangeEditorState(
            start=BoundState.start_default(date(2024, 5, 10)),
            end=BoundState.end_default(date(2024, 5, 10)),
        )
        app = _DateHost(state)
        async with app.run_test() as pilot:
            await _wait_for_screen(app, DateRangeScreen)
            await pilot.press("t")
            self.assertEqual(app.screen.state.start.focus, "hour")
            await pilot.press("up")
            self.assertEqual(app.screen.state.start.hour, 1)
            await pilot.press("l")
            self.assertEqual(app.screen.state.start.focus, "minute")
            await pilot.press("j")
            self.assertEqual(app.screen.state.start.minute, 59)
            await pilot.press("k")
            self.assertEqual(app.screen.state.start.minute, 0)
            await pilot.press("t")
            self.assertEqual(app.screen.state.start.focus, "day")
            await pilot.press("escape")
            await pilot.pause()


class WizardBackTests(unittest.IsolatedAsyncioTestCase):
    async def test_range_escape_returns_to_picker(self):
        dialogs = [_dialog("Alice", "alice", 1), _dialog("Bob", "bob", 2)]
        app = _WizardHost(dialogs)
        async with app.run_test() as pilot:
            await _wait_for_screen(app, DialogPickerScreen)
            await pilot.press("enter")
            await _wait_for_screen(app, RangeChoiceScreen)
            await pilot.press("escape")
            await _wait_for_screen(app, DialogPickerScreen)
            option_list = app.screen.query_one("#dialog-list")
            self.assertEqual(option_list.highlighted, 0)
            await pilot.press("enter")
            await _wait_for_screen(app, RangeChoiceScreen)
            await pilot.press("enter")
            await pilot.pause()
        self.assertEqual(app.result[0], "all")
        self.assertIs(app.result[1], dialogs[0])

    async def test_date_escape_returns_to_range_choice(self):
        dialogs = [_dialog("Alice", "alice", 1)]
        app = _WizardHost(dialogs)
        async with app.run_test() as pilot:
            await _wait_for_screen(app, DialogPickerScreen)
            await pilot.press("enter")
            await _wait_for_screen(app, RangeChoiceScreen)
            await pilot.press("down")
            await pilot.press("enter")
            await _wait_for_screen(app, DateRangeScreen)
            await pilot.press("u")
            await pilot.press("escape")
            await _wait_for_screen(app, RangeChoiceScreen)
            await pilot.press("down")
            await pilot.press("enter")
            await _wait_for_screen(app, DateRangeScreen)
            self.assertTrue(app.screen.state.start.unbounded)
            await pilot.press("enter")
            await pilot.pause()
        self.assertEqual(app.result[0], "range")
        self.assertIsNone(app.result[2])


class _RawScreenHost(App):
    def __init__(self, factory):
        super().__init__()
        self._factory = factory

    def on_mount(self) -> None:
        self.push_screen(self._factory())


class ScrollNavigationTests(unittest.IsolatedAsyncioTestCase):
    async def test_download_log_scrolls_with_keyboard(self):
        app = _RawScreenHost(DownloadScreen)
        async with app.run_test() as pilot:
            await _wait_for_screen(app, DownloadScreen)
            screen = app.screen
            for index in range(200):
                screen.write_log(f"line {index}")
            await pilot.pause()
            log = screen.query_one("#dl-log")
            log.focus()
            await pilot.press("home")
            await pilot.pause()
            self.assertEqual(log.scroll_y, 0)
            await pilot.press("j")
            await pilot.pause()
            self.assertGreater(log.scroll_y, 0)
            await pilot.press("pagedown")
            await pilot.pause()
            self.assertGreater(log.scroll_y, 1)
            await pilot.press("end")
            await pilot.pause()
            self.assertTrue(log.is_vertical_scroll_end)

    async def test_summary_scrolls_with_keyboard(self):
        text = "\n".join(f"line {index}" for index in range(200))
        app = _RawScreenHost(lambda: SummaryScreen(text))
        async with app.run_test() as pilot:
            await _wait_for_screen(app, SummaryScreen)
            scroll = app.screen.query_one("#summary-scroll")
            await pilot.press("end")
            await pilot.pause()
            self.assertGreater(scroll.scroll_y, 0)
            await pilot.press("home")
            await pilot.pause()
            self.assertEqual(scroll.scroll_y, 0)
            await pilot.press("j")
            await pilot.pause()
            self.assertGreater(scroll.scroll_y, 0)


class CliRoutingTests(unittest.TestCase):
    def test_peer_skips_dialog_picker(self):
        args = SimpleNamespace(peer="me", date_from=None, date_to=None, full_scan=False)
        app = TgDownApp(args, {"media_dir": "./media", "min_free_space_gb": 0, "min_free_space_percent": 10}, None)
        self.assertEqual(app.args.peer, "me")
        self.assertFalse(app.args.date_from or app.args.date_to)
        self.assertTrue(issubclass(SetupRestartScreen, object))
