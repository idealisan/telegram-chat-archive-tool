"""Textual TUI for tg-down.

The whole session is one full-screen app: boot checks, optional dialog
and date-range pickers, then a live download dashboard. ``--peer`` skips
the dialog list, ``--from`` / ``--to`` skip the range screens, and the UI
stays interactive. Esc returns to the previous setup step.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widgets import (
    Button,
    Footer,
    Header,
    Input,
    Label,
    OptionList,
    ProgressBar,
    RichLog,
    Static,
)
from textual.widgets.option_list import Option

from datetime_picker import RangeEditorState, days_in_month, render_month, render_time
from dialogs import dump_dialogs, load_dialogs
from downloader import (
    _build_client,
    _reauthorize_client,
    ensure_authorized,
    make_target,
    run_download,
)
from picker import (
    dialog_search_text,
    dialog_title,
    direct_candidate,
    entity_name,
    filter_entries,
    normalize_query,
)
from reporter import log, reporter_scope
from telethon.errors import AuthKeyDuplicatedError
from tg_runtime import TelegramRuntime
from utils import (
    check_disk_space,
    disk_space_summary,
    format_range_bound,
    parse_user_datetime,
)

BACK = "back"
QUIT = "quit"


class VimOptionList(OptionList):
    """OptionList with the same vi aliases used by the rest of the TUI."""

    BINDINGS = [
        Binding("j", "cursor_down", show=False),
        Binding("k", "cursor_up", show=False),
        Binding("h", "cursor_up", show=False),
        Binding("l", "cursor_down", show=False),
        Binding("g", "first", show=False),
        Binding("G", "last", show=False),
    ]


class DialogOptionList(VimOptionList):
    BINDINGS = [Binding("slash", "focus_search", "Search", show=False)]

    def action_focus_search(self) -> None:
        self.screen.action_focus_search()


class SearchInput(Input):
    """Search box that keeps Up/Down/Page keys moving the result list."""

    BINDINGS = [
        Binding("up", "picker_up", show=False),
        Binding("down", "picker_down", show=False),
        Binding("pageup", "picker_page_up", show=False),
        Binding("pagedown", "picker_page_down", show=False),
        Binding("home", "picker_home", show=False),
        Binding("end", "picker_end", show=False),
    ]

    def action_picker_home(self) -> None:
        if self.value:
            self.action_home()
        else:
            self.screen.action_list_first()

    def action_picker_end(self) -> None:
        if self.value:
            self.action_end()
        else:
            self.screen.action_list_last()

    def action_picker_up(self) -> None:
        self.screen.action_list_up()

    def action_picker_down(self) -> None:
        self.screen.action_list_down()

    def action_picker_page_up(self) -> None:
        self.screen.action_list_page_up()

    def action_picker_page_down(self) -> None:
        self.screen.action_list_page_down()


class PromptModal(ModalScreen[str | None]):
    """Single-line prompt used for login and similar questions."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, message: str, *, password: bool = False):
        super().__init__()
        self.message = message
        self.password = password

    def compose(self) -> ComposeResult:
        yield Vertical(
            Label(self.message, id="prompt-label"),
            Input(password=self.password, id="prompt-input"),
            Label("Enter 确认  •  Esc 返回", id="prompt-hint"),
            id="prompt-box",
        )

    def on_mount(self) -> None:
        self.query_one("#prompt-input", Input).focus()

    @on(Input.Submitted, "#prompt-input")
    def _submit(self, event: Input.Submitted) -> None:
        self.dismiss(event.value)

    def action_cancel(self) -> None:
        self.dismiss(None)


class ConfirmModal(ModalScreen[bool]):
    BINDINGS = [
        Binding("y", "yes", "Yes"),
        Binding("n", "no", "No"),
        Binding("escape", "no", "No"),
        Binding("tab", "focus_next", "Switch"),
        Binding("shift+tab", "focus_previous", "Switch"),
        Binding("right", "focus_next", "Next"),
        Binding("left", "focus_previous", "Previous"),
        Binding("l", "focus_next", "Next", show=False),
        Binding("h", "focus_previous", "Previous", show=False),
    ]

    def __init__(self, message: str, *, default_yes: bool = False):
        super().__init__()
        self.message = message
        self.default_yes = default_yes

    def compose(self) -> ComposeResult:
        yield Vertical(
            Label(self.message, id="confirm-label"),
            Horizontal(
                Button("是 (Y)", id="yes", variant="success"),
                Button("否 (N)", id="no", variant="error"),
                id="confirm-buttons",
            ),
            Label("←/→ 切换  •  Enter 确认  •  Y 是  •  N / Esc 否", id="confirm-hint"),
            id="confirm-box",
        )

    def on_mount(self) -> None:
        self.query_one("#no" if not self.default_yes else "#yes", Button).focus()

    @on(Button.Pressed, "#yes")
    def _yes(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, "#no")
    def _no(self) -> None:
        self.dismiss(False)

    def action_focus_next(self) -> None:
        self._focus_choice("next")

    def action_focus_previous(self) -> None:
        self._focus_choice("previous")

    def _focus_choice(self, direction: str) -> None:
        focused = self.focused
        current = getattr(focused, "id", None)
        if direction == "next":
            target = "no" if current == "yes" else "yes"
        else:
            target = "yes" if current == "no" else "no"
        self.query_one(f"#{target}", Button).focus()

    def action_yes(self) -> None:
        self.dismiss(True)

    def action_no(self) -> None:
        self.dismiss(False)


class BootScreen(Screen):
    def compose(self) -> ComposeResult:
        yield Header()
        yield Vertical(
            Static("tg-down", id="boot-title"),
            Static("正在启动 …", id="boot-status"),
            id="boot-body",
        )
        yield Footer()

    def set_status(self, text: str) -> None:
        try:
            self.query_one("#boot-status", Static).update(text)
        except Exception:
            return


class DialogPickerScreen(Screen):
    BINDINGS = [
        Binding("escape", "cancel", "Back"),
        Binding("enter", "accept", "Confirm"),
        Binding("tab", "focus_list", "List", priority=True),
        Binding("shift+tab", "focus_search", "Search", priority=True),
        Binding("up", "list_up", "Up"),
        Binding("down", "list_down", "Down"),
        Binding("pageup", "list_page_up", "Page up"),
        Binding("pagedown", "list_page_down", "Page down"),
        Binding("home", "list_first", "First"),
        Binding("end", "list_last", "Last"),
    ]

    def __init__(self, dialogs, resolve, preferred=None):
        super().__init__()
        self.dialogs = dialogs
        self.resolve = resolve
        self.preferred = preferred
        self.entries = [
            {"dialog": d, "title": dialog_title(d), "search": dialog_search_text(d)}
            for d in dialogs
        ]
        self.visible_entries: list[dict] = []
        self.error = ""

    def compose(self) -> ComposeResult:
        yield Header()
        yield Vertical(
            SearchInput(placeholder="搜索对话：名称 / 用户名 / ID / t.me 链接", id="search"),
            DialogOptionList(id="dialog-list"),
            Static("", id="picker-status"),
            id="picker-body",
        )
        yield Footer()

    def on_mount(self) -> None:
        self._refresh_list("")
        self.query_one("#search", Input).focus()

    def _refresh_list(self, query: str) -> None:
        items = filter_entries(self.entries, normalize_query(query))
        cand = direct_candidate(query) if self.resolve else None
        if cand is not None:
            items = list(items) + [{
                "dialog": None,
                "title": f"⟶  直接打开 '{cand}'（不在会话列表中）",
                "search": "",
                "direct": cand,
            }]
        self.visible_entries = items
        option_list = self.query_one("#dialog-list", OptionList)
        option_list.clear_options()
        if not items:
            option_list.add_option(Option("(没有匹配项，继续输入或 Esc 返回)", id="empty", disabled=True))
        else:
            highlighted = 0
            for i, entry in enumerate(items):
                option_list.add_option(Option(entry["title"], id=str(i)))
                if self._is_preferred(entry):
                    highlighted = i
            option_list.highlighted = highlighted
        status = self.error or (
            f"{len(self.entries)} 个对话  •  ↑/↓ / j k 选择  •  PgUp/PgDn 翻页  •  "
            "Tab 切焦点  •  / 搜索  •  Enter 确认  •  Esc 退出"
        )
        self.query_one("#picker-status", Static).update(status)

    def focus_search(self) -> None:
        self.query_one("#search", Input).focus()

    def focus_list(self) -> None:
        option_list = self.query_one("#dialog-list", DialogOptionList)
        if option_list.option_count:
            option_list.focus()

    def action_focus_search(self) -> None:
        self.focus_search()

    def action_focus_list(self) -> None:
        self.focus_list()

    def _move_list(self, action: str) -> None:
        option_list = self.query_one("#dialog-list", DialogOptionList)
        action_map = {
            "up": option_list.action_cursor_up,
            "down": option_list.action_cursor_down,
            "pageup": option_list.action_page_up,
            "pagedown": option_list.action_page_down,
            "first": option_list.action_first,
            "last": option_list.action_last,
        }
        action_map[action]()

    def action_list_up(self) -> None:
        self._move_list("up")

    def action_list_down(self) -> None:
        self._move_list("down")

    def action_list_page_up(self) -> None:
        self._move_list("pageup")

    def action_list_page_down(self) -> None:
        self._move_list("pagedown")

    def action_list_first(self) -> None:
        self._move_list("first")

    def action_list_last(self) -> None:
        self._move_list("last")

    def _is_preferred(self, entry: dict) -> bool:
        preferred = self.preferred
        if preferred is None or entry.get("dialog") is None:
            return False
        current = getattr(entry["dialog"], "entity", None)
        other = getattr(preferred, "entity", preferred)
        if current is None or other is None:
            return entry["dialog"] is preferred
        if getattr(current, "is_self", False) and getattr(other, "is_self", False):
            return True
        return getattr(current, "id", None) == getattr(other, "id", object())

    @on(Input.Changed, "#search")
    def _on_search(self, event: Input.Changed) -> None:
        self.error = ""
        self._refresh_list(event.value)

    @on(Input.Submitted, "#search")
    def _on_search_submit(self) -> None:
        self.action_accept()

    @on(OptionList.OptionSelected, "#dialog-list")
    def _on_option(self, event: OptionList.OptionSelected) -> None:
        self.action_accept()

    def action_cancel(self) -> None:
        self.run_worker(self._confirm_quit(), exclusive=True)

    async def _confirm_quit(self) -> None:
        confirmed = await self.app.push_screen_wait(ConfirmModal("退出 tg-down？"))
        if confirmed:
            self.dismiss(QUIT)

    def action_accept(self) -> None:
        option_list = self.query_one("#dialog-list", DialogOptionList)
        index = option_list.highlighted
        if index is None or not self.visible_entries or index >= len(self.visible_entries):
            return
        entry = self.visible_entries[index]
        if "direct" in entry:
            self.run_worker(self._resolve_direct(entry["direct"]), exclusive=True)
            return
        self.dismiss(entry["dialog"])

    async def _resolve_direct(self, candidate) -> None:
        self.query_one("#picker-status", Static).update(f"正在打开 '{candidate}' …")
        try:
            entity = await self.resolve(candidate)
        except Exception as exc:
            self.error = f"无法打开 '{candidate}': {exc}"
            self.query_one("#picker-status", Static).update(self.error)
            return
        self.dismiss(SimpleNamespace(entity=entity, name=entity_name(entity)))


class RangeChoiceScreen(Screen):
    BINDINGS = [
        Binding("escape", "cancel", "Back"),
        Binding("enter", "accept", "Confirm"),
        Binding("j", "cursor_down", "Down", show=False),
        Binding("k", "cursor_up", "Up", show=False),
        Binding("1", "choose_all", "All", show=False),
        Binding("2", "choose_range", "Range", show=False),
    ]

    def compose(self) -> ComposeResult:
        yield Header()
        yield Vertical(
            Static("选择下载范围", id="range-title"),
            VimOptionList(
                Option("全部历史", id="all"),
                Option("指定起止时间", id="range"),
                id="range-list",
            ),
            Static("↑/↓ 或 j/k 选择  •  1 全部历史  •  2 指定时间  •  Enter 确认  •  Esc 返回", id="range-hint"),
            id="range-body",
        )
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#range-list", OptionList).highlighted = 0
        self.query_one("#range-list", OptionList).focus()

    @on(OptionList.OptionSelected, "#range-list")
    def _selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option.id)

    def action_cancel(self) -> None:
        self.dismiss(BACK)

    def action_cursor_down(self) -> None:
        self.query_one("#range-list", VimOptionList).action_cursor_down()

    def action_cursor_up(self) -> None:
        self.query_one("#range-list", VimOptionList).action_cursor_up()

    def action_choose_all(self) -> None:
        self.dismiss("all")

    def action_choose_range(self) -> None:
        self.dismiss("range")

    def action_accept(self) -> None:
        option_list = self.query_one("#range-list", OptionList)
        option = option_list.get_option_at_index(option_list.highlighted or 0)
        self.dismiss(option.id)


class SetupRestartScreen(Screen):
    """Shown when --peer skipped the dialog picker and the user went back."""

    BINDINGS = [
        Binding("escape", "cancel", "Back"),
        Binding("enter", "accept", "Continue"),
        Binding("r", "accept", "Retry", show=False),
    ]

    def compose(self) -> ComposeResult:
        yield Header()
        yield Vertical(
            Static("已通过 --peer 指定对话，跳过了对话选择。", id="restart-title"),
            Static("Enter / R 继续选择下载范围  •  Esc 确认是否退出", id="restart-hint"),
            id="restart-body",
        )
        yield Footer()

    def action_accept(self) -> None:
        self.dismiss("continue")

    def action_cancel(self) -> None:
        self.run_worker(self._confirm_quit(), exclusive=True)

    async def _confirm_quit(self) -> None:
        confirmed = await self.app.push_screen_wait(ConfirmModal("退出 tg-down？"))
        if confirmed:
            self.dismiss(QUIT)


class DateRangeScreen(Screen):
    BINDINGS = [
        Binding("escape", "cancel", "Back"),
        Binding("enter", "accept", "Confirm"),
        Binding("tab", "next_side", "Next", priority=True),
        Binding("shift+tab", "prev_side", "Prev", priority=True),
        Binding("u", "toggle_unbounded", "Unbounded"),
        Binding("[", "prev_month", "Prev month"),
        Binding("]", "next_month", "Next month"),
        Binding("comma", "prev_field", "Prev field"),
        Binding("full_stop", "next_field", "Next field"),
        Binding("t", "enter_time", "Time", show=False),
        Binding("left", "left", "Left"),
        Binding("right", "right", "Right"),
        Binding("up", "up", "Up"),
        Binding("down", "down", "Down"),
        Binding("h", "left", "Left", show=False),
        Binding("l", "right", "Right", show=False),
        Binding("k", "up", "Up", show=False),
        Binding("j", "down", "Down", show=False),
        Binding("pageup", "prev_month", "Prev month"),
        Binding("pagedown", "next_month", "Next month"),
        Binding("home", "month_start", "Month start", show=False),
        Binding("end", "month_end", "Month end", show=False),
    ]

    can_focus = True

    def __init__(self, state: RangeEditorState | None = None):
        super().__init__()
        self.state = state or RangeEditorState()

    def compose(self) -> ComposeResult:
        yield Header()
        yield Vertical(
            Static("本机时区。默认开始当天 00:00:00，结束当天 23:59:59。U 切换该端是否不限制。", id="date-help"),
            Horizontal(
                Vertical(
                    Static("", id="start-title"),
                    Static("", id="start-calendar"),
                    Static("", id="start-time"),
                    id="start-panel",
                ),
                Vertical(
                    Static("", id="end-title"),
                    Static("", id="end-calendar"),
                    Static("", id="end-time"),
                    id="end-panel",
                ),
                id="date-panels",
            ),
            Static("", id="date-error"),
            Static(
                "Tab 开始/结束  •  ←/→ 选日  •  ↑/↓ 上下周  •  PgUp/PgDn 或 [ ] 换月  •  "
                "Home/End 月首/月末  •  t / , . 时间  •  U 不限制  •  Enter 确认  •  Esc 返回",
                id="date-hint",
            ),
            id="date-body",
        )
        yield Footer()

    def on_mount(self) -> None:
        self.focus()
        self._refresh()

    def _refresh(self) -> None:
        for side, bound in (("start", self.state.start), ("end", self.state.end)):
            active = "▶ " if self.state.active == side else "  "
            title = "开始" if side == "start" else "结束"
            self.query_one(f"#{side}-title", Static).update(f"{active}{title}：{bound.summary()}")
            self.query_one(f"#{side}-calendar", Static).update(
                "不限制" if bound.unbounded else render_month(bound)
            )
            self.query_one(f"#{side}-time", Static).update(
                "" if bound.unbounded else render_time(bound)
            )

    def action_next_side(self) -> None:
        self.state.switch_side()
        self._refresh()

    def action_prev_side(self) -> None:
        self.state.switch_side()
        self._refresh()

    def action_toggle_unbounded(self) -> None:
        self.state.current().toggle_unbounded()
        self.query_one("#date-error", Static).update("")
        self._refresh()

    def action_prev_month(self) -> None:
        current = self.state.current()
        if not current.unbounded:
            current.change_month(-1)
            self._refresh()

    def action_next_month(self) -> None:
        current = self.state.current()
        if not current.unbounded:
            current.change_month(1)
            self._refresh()

    def action_prev_field(self) -> None:
        current = self.state.current()
        if current.unbounded:
            return
        current.cycle_focus(-1)
        self._refresh()

    def action_next_field(self) -> None:
        current = self.state.current()
        if current.unbounded:
            return
        current.cycle_focus(1)
        self._refresh()

    def action_enter_time(self) -> None:
        current = self.state.current()
        if current.unbounded:
            return
        current.focus = "hour" if current.focus == "day" else "day"
        self._refresh()

    def action_month_start(self) -> None:
        current = self.state.current()
        if not current.unbounded:
            current.day = 1
            self._refresh()

    def action_month_end(self) -> None:
        current = self.state.current()
        if not current.unbounded:
            current.day = days_in_month(current.year, current.month)
            self._refresh()

    def action_left(self) -> None:
        current = self.state.current()
        if current.unbounded:
            return
        if current.focus == "day":
            current.move_day(-1)
        else:
            current.cycle_focus(-1)
        self._refresh()

    def action_right(self) -> None:
        current = self.state.current()
        if current.unbounded:
            return
        if current.focus == "day":
            current.move_day(1)
        else:
            current.cycle_focus(1)
        self._refresh()

    def action_up(self) -> None:
        current = self.state.current()
        if current.unbounded:
            return
        if current.focus == "day":
            current.move_day(-7)
        else:
            current.nudge(1)
        self._refresh()

    def action_down(self) -> None:
        current = self.state.current()
        if current.unbounded:
            return
        if current.focus == "day":
            current.move_day(7)
        else:
            current.nudge(-1)
        self._refresh()

    def action_accept(self) -> None:
        error = self.state.validate()
        if error:
            self.query_one("#date-error", Static).update(error)
            return
        date_from, date_to = self.state.result()
        self.dismiss(SimpleNamespace(date_from=date_from, date_to=date_to, state=self.state))

    def action_cancel(self) -> None:
        self.dismiss(BACK)


class DownloadScreen(Screen):
    BINDINGS = [
        Binding("q", "request_quit", "Quit"),
        Binding("ctrl+c", "request_quit", "Quit"),
        Binding("up", "log_up", "Up", show=False),
        Binding("down", "log_down", "Down", show=False),
        Binding("k", "log_up", "Up", show=False),
        Binding("j", "log_down", "Down", show=False),
        Binding("pageup", "log_page_up", "Page up", show=False),
        Binding("pagedown", "log_page_down", "Page down", show=False),
        Binding("home", "log_home", "Top", show=False),
        Binding("end", "log_end", "Bottom", show=False),
    ]

    def compose(self) -> ComposeResult:
        yield Header()
        yield Vertical(
            Static("准备下载 …", id="dl-target"),
            Static("", id="dl-status"),
            ProgressBar(total=100, show_eta=False, id="dl-progress"),
            Static("", id="dl-file"),
            RichLog(id="dl-log", highlight=False, markup=False, wrap=True),
            Static("↑/↓ / j k 滚动日志  •  PgUp/PgDn 翻页  •  q / Ctrl+C 停止（进度会保存）", id="dl-hint"),
            id="dl-body",
        )
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#dl-log", RichLog).focus()

    def _scroll_log(self, action: str) -> None:
        getattr(self.query_one("#dl-log", RichLog), action)()

    def action_log_up(self) -> None:
        self._scroll_log("scroll_up")

    def action_log_down(self) -> None:
        self._scroll_log("scroll_down")

    def action_log_page_up(self) -> None:
        self._scroll_log("scroll_page_up")

    def action_log_page_down(self) -> None:
        self._scroll_log("scroll_page_down")

    def action_log_home(self) -> None:
        self._scroll_log("scroll_home")

    def action_log_end(self) -> None:
        self._scroll_log("scroll_end")

    def set_target(self, text: str) -> None:
        self.query_one("#dl-target", Static).update(text)

    def set_status(self, text: str) -> None:
        self.query_one("#dl-status", Static).update(text)

    def set_file_progress(self, received: int, total: int | None, filename: str) -> None:
        bar = self.query_one("#dl-progress", ProgressBar)
        if total:
            bar.update(total=total, progress=min(received, total))
            pct = received / total * 100 if total else 0
            self.query_one("#dl-file", Static).update(f"{filename}  {pct:5.1f}%")
        else:
            bar.update(total=100, progress=0)
            self.query_one("#dl-file", Static).update(filename)

    def clear_file_progress(self) -> None:
        self.query_one("#dl-progress", ProgressBar).update(total=100, progress=0)
        self.query_one("#dl-file", Static).update("")

    def write_log(self, message: str) -> None:
        self.query_one("#dl-log", RichLog).write(message.rstrip("\n"))

    def action_request_quit(self) -> None:
        self.app.action_quit_download()


class SummaryScreen(Screen):
    BINDINGS = [
        Binding("enter", "close", "Close"),
        Binding("q", "close", "Close"),
        Binding("escape", "close", "Close"),
        Binding("up", "scroll_up", "Up", show=False),
        Binding("down", "scroll_down", "Down", show=False),
        Binding("k", "scroll_up", "Up", show=False),
        Binding("j", "scroll_down", "Down", show=False),
        Binding("pageup", "scroll_page_up", "Page up", show=False),
        Binding("pagedown", "scroll_page_down", "Page down", show=False),
        Binding("home", "scroll_home", "Top", show=False),
        Binding("end", "scroll_end", "Bottom", show=False),
    ]

    def __init__(self, text: str):
        super().__init__()
        self.text = text

    def compose(self) -> ComposeResult:
        yield Header()
        yield Vertical(
            Static("本次运行结束", id="summary-title"),
            VerticalScroll(Static(self.text, id="summary-body"), id="summary-scroll"),
            Static("↑/↓ / j k 滚动  •  PgUp/PgDn 翻页  •  Enter / q / Esc 退出", id="summary-hint"),
            id="summary-wrap",
        )
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#summary-scroll", VerticalScroll).focus()

    def action_scroll_up(self) -> None:
        self.query_one("#summary-scroll", VerticalScroll).scroll_up()

    def action_scroll_down(self) -> None:
        self.query_one("#summary-scroll", VerticalScroll).scroll_down()

    def action_scroll_page_up(self) -> None:
        self.query_one("#summary-scroll", VerticalScroll).scroll_page_up()

    def action_scroll_page_down(self) -> None:
        self.query_one("#summary-scroll", VerticalScroll).scroll_page_down()

    def action_scroll_home(self) -> None:
        self.query_one("#summary-scroll", VerticalScroll).scroll_home()

    def action_scroll_end(self) -> None:
        self.query_one("#summary-scroll", VerticalScroll).scroll_end()

    def action_close(self) -> None:
        self.app.exit()


class TuiReporter:
    def __init__(self, app: "TgDownApp"):
        self.app = app

    def _call_ui(self, callback, *args) -> None:
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self.app.tui_loop:
            callback(*args)
            return
        self.app.call_from_thread(callback, *args)

    def log(self, message: str) -> None:
        self._call_ui(self.app.write_log, message)

    def status(self, **fields) -> None:
        self._call_ui(self.app.apply_status, fields)

    def progress(self, received: int, total: int | None, speed: float, filename: str) -> None:
        self._call_ui(self.app.apply_progress, received, total, speed, filename)

    def progress_end(self) -> None:
        self._call_ui(self.app.clear_progress)

    async def _await_ui(self, coro):
        tui_loop = self.app.tui_loop
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if tui_loop is None or running is tui_loop:
            return await coro
        future = asyncio.run_coroutine_threadsafe(coro, tui_loop)
        return await asyncio.wrap_future(future, loop=running)

    async def confirm(self, message: str, *, default_yes: bool = False) -> bool:
        result = await self._await_ui(
            self.app.push_screen_wait(ConfirmModal(message, default_yes=default_yes))
        )
        return bool(result)

    async def prompt(self, message: str, *, password: bool = False) -> str:
        while True:
            result = await self._await_ui(
                self.app.push_screen_wait(PromptModal(message, password=password))
            )
            if result is not None:
                return result


class TgDownApp(App):
    TITLE = "tg-down"
    CSS = """
    Screen { background: $surface; }
    #boot-body, #picker-body, #range-body, #date-body, #dl-body, #summary-wrap {
        padding: 1 2;
        height: 1fr;
    }
    #boot-title, #range-title, #summary-title { text-style: bold; margin-bottom: 1; }
    #dialog-list, #range-list, #dl-log { height: 1fr; }
    #summary-scroll { height: 1fr; }
    #date-panels { height: auto; }
    #start-panel, #end-panel {
        width: 1fr;
        padding: 0 1;
        border: solid $primary;
        margin-right: 1;
    }
    #restart-body { padding: 1 2; height: 1fr; }
    #restart-title { text-style: bold; margin-bottom: 1; }
    #picker-status, #dl-status, #dl-file, #dl-hint, #range-hint, #date-hint, #summary-hint, #restart-hint {
        color: $text-muted;
        margin-top: 1;
    }
    #prompt-box, #confirm-box {
        width: 70;
        padding: 1 2;
        background: $panel;
        border: solid $accent;
    }
    PromptModal, ConfirmModal { align: center middle; }
    #confirm-buttons { height: auto; margin-top: 1; }
    #dl-progress { margin-top: 1; }
    """
    BINDINGS = [Binding("ctrl+c", "quit_download", "Quit", show=False)]

    def __init__(self, args, cfg: dict, debug_path: str | None):
        super().__init__()
        self.args = args
        self.cfg = cfg
        self.debug_path = debug_path
        self.reporter = TuiReporter(self)
        self._download_worker = None
        self._summary_lines: list[str] = []
        self.tui_loop: asyncio.AbstractEventLoop | None = None
        self._runtime = TelegramRuntime()

    async def on_mount(self) -> None:
        self.tui_loop = asyncio.get_running_loop()
        await self.push_screen(BootScreen())
        self._runtime.start()
        self._pipeline_worker = self.run_worker(self._pipeline(), exclusive=True)

    def on_unmount(self) -> None:
        self._runtime.stop()

    def write_log(self, message: str) -> None:
        text = message.rstrip("\n")
        if not text:
            return
        self._summary_lines.append(text)
        screen = self.screen
        if isinstance(screen, DownloadScreen):
            screen.write_log(text)
        elif isinstance(screen, BootScreen):
            screen.set_status(text)
        elif isinstance(screen, SummaryScreen):
            pass

    def apply_status(self, fields: dict) -> None:
        screen = self.screen
        if not isinstance(screen, DownloadScreen):
            return
        phase = fields.get("phase")
        if phase == "disk-wait":
            screen.set_status(f"磁盘空间不足，已暂停：{fields.get('detail', '')}")
        elif phase == "download":
            screen.set_status(
                f"已处理 {fields.get('processed', 0)} 条  •  "
                f"消息 ID {fields.get('message_id', '?')}  •  "
                f"{fields.get('media_type', 'text')}"
            )

    def apply_progress(self, received: int, total: int | None, speed: float, filename: str) -> None:
        screen = self.screen
        if isinstance(screen, DownloadScreen):
            screen.set_file_progress(received, total, filename)

    def clear_progress(self) -> None:
        screen = self.screen
        if isinstance(screen, DownloadScreen):
            screen.clear_file_progress()

    def action_quit_download(self) -> None:
        worker = self._pipeline_worker
        if worker is not None and not worker.is_finished:
            worker.cancel()
        else:
            self.exit()

    async def _wait_for_disk(self) -> None:
        media_dir = self.cfg["media_dir"]
        min_gb = self.cfg["min_free_space_gb"]
        min_percent = self.cfg["min_free_space_percent"]
        boot = self.screen if isinstance(self.screen, BootScreen) else None
        if boot:
            boot.set_status("正在检查磁盘空间 …")
        if check_disk_space(media_dir, min_percent, min_gb):
            log(f"[OK]    {disk_space_summary(media_dir, min_percent, min_gb)} on '{media_dir}'.")
            return
        log(
            f"[WARN] Not enough free disk space "
            f"({disk_space_summary(media_dir, min_percent, min_gb)}). "
            f"Waiting for cleanup — download starts automatically."
        )
        while not check_disk_space(media_dir, min_percent, min_gb):
            if isinstance(self.screen, BootScreen):
                self.screen.set_status(
                    f"磁盘空间不足：{disk_space_summary(media_dir, min_percent, min_gb)}，每分钟重试 …"
                )
            await asyncio.sleep(60)
        log(f"[OK]    {disk_space_summary(media_dir, min_percent, min_gb)} on '{media_dir}'.")

    async def _connect(self):
        client = _build_client(self.cfg)
        try:
            await ensure_authorized(client)
        except AuthKeyDuplicatedError:
            client = await _reauthorize_client(client, self.cfg, startup=True)
        log("[INFO] Connected to Telegram.")
        return client

    async def _resolve_cli_target(self, client):
        peer_arg = self.args.peer
        if peer_arg.strip().lower() == "me":
            return make_target("me")
        entity = await self._runtime.run(
            lambda: client.get_entity(peer_arg),
            reporter=self.reporter,
        )
        return make_target(entity, name=entity_name(entity))

    async def _load_picker(self, client):
        dialogs, origins = await self._runtime.run(
            lambda: load_dialogs(client),
            reporter=self.reporter,
        )
        if self.debug_path:
            dump_dialogs(self.debug_path, dialogs, origins)
        if not dialogs:
            log("[WARN] No dialogs found on this account.")
            return None, None

        async def _resolve_direct(query):
            return await self._runtime.run(
                lambda: client.get_entity(query),
                reporter=self.reporter,
            )

        return dialogs, _resolve_direct

    def _cli_range(self):
        args = self.args
        date_from = parse_user_datetime(args.date_from, end_of_day=False)
        date_to = parse_user_datetime(args.date_to, end_of_day=True)
        if date_from and date_to and date_from > date_to:
            raise ValueError("--from is later than --to.")
        return date_from, date_to

    async def _choose_range(self, range_state: RangeEditorState):
        """Run range choice + datetime widget. Returns BACK, QUIT, or (from, to)."""
        while True:
            choice = await self.push_screen_wait(RangeChoiceScreen())
            if choice == BACK:
                return BACK
            if choice == "all":
                return None, None
            chosen = await self.push_screen_wait(DateRangeScreen(range_state))
            if chosen == BACK:
                continue
            return chosen.date_from, chosen.date_to

    async def _setup_wizard(self, client):
        """Interactive setup that can step backward. Returns (target, from, to) or QUIT/None."""
        peer_mode = bool(self.args.peer)
        range_state = RangeEditorState()
        dialogs = resolve = None
        target = None
        last_chosen = None

        if peer_mode:
            target = await self._resolve_cli_target(client)
        else:
            dialogs, resolve = await self._load_picker(client)
            if dialogs is None:
                return None

        if self.args.date_from or self.args.date_to:
            if not peer_mode:
                chosen = await self.push_screen_wait(DialogPickerScreen(dialogs, resolve))
                if chosen == QUIT:
                    return QUIT
                target = make_target(chosen.entity, name=chosen.name)
            return target, *self._cli_range()

        while True:
            if not peer_mode:
                chosen = await self.push_screen_wait(
                    DialogPickerScreen(dialogs, resolve, preferred=last_chosen)
                )
                if chosen == QUIT:
                    return QUIT
                last_chosen = chosen
                target = make_target(chosen.entity, name=chosen.name)

            selected = await self._choose_range(range_state)
            if selected != BACK:
                date_from, date_to = selected
                return target, date_from, date_to

            if peer_mode:
                restart = await self.push_screen_wait(SetupRestartScreen())
                if restart == QUIT:
                    return QUIT
                continue
            # Range Esc returns to the dialog picker; keep the chosen dialog
            # available if the user confirms the same chat again.

    async def _pipeline(self) -> None:
        with reporter_scope(self.reporter):
            try:
                await self._wait_for_disk()
                if isinstance(self.screen, BootScreen):
                    self.screen.set_status("正在连接 Telegram …")
                client = await self._runtime.run(self._connect, reporter=self.reporter)
                try:
                    setup = await self._setup_wizard(client)
                finally:
                    await self._runtime.run(client.disconnect, reporter=self.reporter)
                if setup is None:
                    log("[INFO] No dialog selected, exiting.")
                    self.exit()
                    return
                if setup == QUIT:
                    log("[INFO] Setup cancelled, exiting.")
                    self.exit()
                    return

                target, date_from, date_to = setup

                range_text = ""
                if date_from or date_to:
                    range_text = (
                        f"  •  {format_range_bound(date_from, empty='最早')} → "
                        f"{format_range_bound(date_to, empty='最新')}"
                    )
                download = DownloadScreen()
                await self.push_screen(download)
                download.set_target(f"{target.label} [{target.key}]{range_text}")
                download.set_status("正在下载 …")
                await self._runtime.run(
                    lambda: run_download(
                        self.cfg,
                        target,
                        full_scan=self.args.full_scan,
                        date_from=date_from,
                        date_to=date_to,
                    ),
                    reporter=self.reporter,
                )
                summary = "\n".join(self._summary_lines[-20:]) or "下载已结束。"
                await self.push_screen_wait(SummaryScreen(summary))
            except asyncio.CancelledError:
                log("[INFO] Aborted by user.")
                summary = "\n".join(self._summary_lines[-20:]) or "已取消。"
                await self.push_screen(SummaryScreen(summary))
            except Exception as exc:
                log(f"[ERROR] {type(exc).__name__}: {exc}")
                await self.push_screen(SummaryScreen(f"{type(exc).__name__}: {exc}"))


def run_tui(args, cfg: dict, debug_path: str | None) -> None:
    TgDownApp(args, cfg, debug_path).run()
