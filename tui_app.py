"""Textual TUI for tg-down.

The whole session is one full-screen app: boot checks, optional dialog
and date-range pickers, then a live download dashboard. CLI flags such as
``--peer`` / ``--from`` / ``--to`` skip the matching setup screens and
drop straight into the running dashboard; the UI stays interactive.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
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
            Label("Enter 确认  •  Esc 取消", id="prompt-hint"),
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
            Label("Y 是  •  N / Esc 否", id="confirm-hint"),
            id="confirm-box",
        )

    @on(Button.Pressed, "#yes")
    def _yes(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, "#no")
    def _no(self) -> None:
        self.dismiss(False)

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
        Binding("escape", "cancel", "Cancel"),
        Binding("enter", "accept", "Confirm"),
    ]

    def __init__(self, dialogs, resolve):
        super().__init__()
        self.dialogs = dialogs
        self.resolve = resolve
        self.entries = [
            {"dialog": d, "title": dialog_title(d), "search": dialog_search_text(d)}
            for d in dialogs
        ]
        self.visible_entries: list[dict] = []
        self.error = ""

    def compose(self) -> ComposeResult:
        yield Header()
        yield Vertical(
            Input(placeholder="搜索对话：名称 / 用户名 / ID / t.me 链接", id="search"),
            OptionList(id="dialog-list"),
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
            option_list.add_option(Option("(没有匹配项，继续输入或 Esc 取消)", id="empty", disabled=True))
        else:
            for i, entry in enumerate(items):
                option_list.add_option(Option(entry["title"], id=str(i)))
            option_list.highlighted = 0
        status = self.error or f"{len(self.entries)} 个对话  •  输入筛选  •  ↑/↓ 选择  •  Enter 确认  •  Esc 取消"
        self.query_one("#picker-status", Static).update(status)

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
        self.dismiss(None)

    def action_accept(self) -> None:
        option_list = self.query_one("#dialog-list", OptionList)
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
        Binding("escape", "cancel", "Cancel"),
        Binding("enter", "accept", "Confirm"),
    ]

    def compose(self) -> ComposeResult:
        yield Header()
        yield Vertical(
            Static("选择下载范围", id="range-title"),
            OptionList(
                Option("全部历史", id="all"),
                Option("指定起止时间", id="range"),
                id="range-list",
            ),
            Static("↑/↓ 选择  •  Enter 确认  •  Esc 取消", id="range-hint"),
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
        self.dismiss(None)

    def action_accept(self) -> None:
        option_list = self.query_one("#range-list", OptionList)
        option = option_list.get_option_at_index(option_list.highlighted or 0)
        self.dismiss(option.id)


class DateRangeScreen(Screen):
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def compose(self) -> ComposeResult:
        yield Header()
        yield Vertical(
            Static("按本机时区填写。只写日期时，开始=当天 00:00:00，结束=当天 23:59:59。留空表示该端不限制。", id="date-help"),
            Label("开始时间 (YYYY-MM-DD[ HH:MM[:SS]])"),
            Input(placeholder="留空 = 最早", id="date-from"),
            Label("结束时间 (YYYY-MM-DD[ HH:MM[:SS]])"),
            Input(placeholder="留空 = 最新", id="date-to"),
            Static("", id="date-error"),
            Static("Enter 在结束时间确认  •  Esc 取消", id="date-hint"),
            id="date-body",
        )
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#date-from", Input).focus()

    @on(Input.Submitted, "#date-from")
    def _from_submitted(self) -> None:
        self.query_one("#date-to", Input).focus()

    @on(Input.Submitted, "#date-to")
    def _to_submitted(self) -> None:
        raw_from = self.query_one("#date-from", Input).value
        raw_to = self.query_one("#date-to", Input).value
        try:
            date_from = parse_user_datetime(raw_from, end_of_day=False)
            date_to = parse_user_datetime(raw_to, end_of_day=True)
        except ValueError as exc:
            self.query_one("#date-error", Static).update(str(exc))
            return
        if date_from and date_to and date_from > date_to:
            self.query_one("#date-error", Static).update("开始时间晚于结束时间。")
            return
        self.dismiss(SimpleNamespace(date_from=date_from, date_to=date_to))

    def action_cancel(self) -> None:
        self.dismiss(None)


class DownloadScreen(Screen):
    BINDINGS = [
        Binding("q", "request_quit", "Quit"),
        Binding("ctrl+c", "request_quit", "Quit"),
    ]

    def compose(self) -> ComposeResult:
        yield Header()
        yield Vertical(
            Static("准备下载 …", id="dl-target"),
            Static("", id="dl-status"),
            ProgressBar(total=100, show_eta=False, id="dl-progress"),
            Static("", id="dl-file"),
            RichLog(id="dl-log", highlight=False, markup=False, wrap=True),
            Static("q / Ctrl+C 停止（进度会保存）", id="dl-hint"),
            id="dl-body",
        )
        yield Footer()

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
    ]

    def __init__(self, text: str):
        super().__init__()
        self.text = text

    def compose(self) -> ComposeResult:
        yield Header()
        yield Vertical(
            Static("本次运行结束", id="summary-title"),
            Static(self.text, id="summary-body"),
            Static("Enter / q 退出", id="summary-hint"),
            id="summary-wrap",
        )
        yield Footer()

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
        result = await self._await_ui(
            self.app.push_screen_wait(PromptModal(message, password=password))
        )
        if result is None:
            raise asyncio.CancelledError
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
    #picker-status, #dl-status, #dl-file, #dl-hint, #range-hint, #date-hint, #summary-hint {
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

    async def _select_target(self, client):
        peer_arg = self.args.peer
        if peer_arg:
            if peer_arg.strip().lower() == "me":
                return make_target("me")
            entity = await self._runtime.run(
                lambda: client.get_entity(peer_arg),
                reporter=self.reporter,
            )
            return make_target(entity, name=entity_name(entity))

        dialogs, origins = await self._runtime.run(
            lambda: load_dialogs(client),
            reporter=self.reporter,
        )
        if self.debug_path:
            dump_dialogs(self.debug_path, dialogs, origins)
        if not dialogs:
            log("[WARN] No dialogs found on this account.")
            return None

        async def _resolve_direct(query):
            return await self._runtime.run(
                lambda: client.get_entity(query),
                reporter=self.reporter,
            )

        chosen = await self.push_screen_wait(DialogPickerScreen(dialogs, _resolve_direct))
        if chosen is None:
            return None
        return make_target(chosen.entity, name=chosen.name)

    async def _select_range(self):
        args = self.args
        if args.date_from or args.date_to:
            date_from = parse_user_datetime(args.date_from, end_of_day=False)
            date_to = parse_user_datetime(args.date_to, end_of_day=True)
            if date_from and date_to and date_from > date_to:
                raise ValueError("--from is later than --to.")
            return date_from, date_to
        if args.peer:
            # CLI target: skip the range screen and download full history
            # unless --from/--to were given.
            return None, None

        choice = await self.push_screen_wait(RangeChoiceScreen())
        if choice is None:
            return "cancel", None
        if choice == "all":
            return None, None
        chosen = await self.push_screen_wait(DateRangeScreen())
        if chosen is None:
            return "cancel", None
        return chosen.date_from, chosen.date_to

    async def _pipeline(self) -> None:
        with reporter_scope(self.reporter):
            try:
                await self._wait_for_disk()
                if isinstance(self.screen, BootScreen):
                    self.screen.set_status("正在连接 Telegram …")
                client = await self._runtime.run(self._connect, reporter=self.reporter)
                try:
                    target = await self._select_target(client)
                finally:
                    await self._runtime.run(client.disconnect, reporter=self.reporter)
                if target is None:
                    log("[INFO] No dialog selected, exiting.")
                    self.exit()
                    return

                date_from, date_to = await self._select_range()
                if date_from == "cancel":
                    log("[INFO] No date range selected, exiting.")
                    self.exit()
                    return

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
