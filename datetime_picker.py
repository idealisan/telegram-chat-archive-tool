"""Keyboard date/time bound state for the TUI range screen."""

from __future__ import annotations

import calendar
from dataclasses import dataclass, field, replace
from datetime import date, datetime

from utils import local_tz, parse_user_datetime

TIME_FIELDS = ("hour", "minute", "second")
FOCUS_ORDER = ("day",) + TIME_FIELDS


def days_in_month(year: int, month: int) -> int:
    return calendar.monthrange(year, month)[1]


def clamp_day(year: int, month: int, day: int) -> int:
    return max(1, min(day, days_in_month(year, month)))


def shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    month += delta
    while month < 1:
        month += 12
        year -= 1
    while month > 12:
        month -= 12
        year += 1
    return year, month


@dataclass
class BoundState:
    """One end of the download window."""

    unbounded: bool
    year: int
    month: int
    day: int
    hour: int
    minute: int
    second: int
    focus: str = "day"  # day | hour | minute | second

    @classmethod
    def start_default(cls, today: date | None = None) -> "BoundState":
        today = today or datetime.now(local_tz()).date()
        return cls(False, today.year, today.month, today.day, 0, 0, 0)

    @classmethod
    def end_default(cls, today: date | None = None) -> "BoundState":
        today = today or datetime.now(local_tz()).date()
        return cls(False, today.year, today.month, today.day, 23, 59, 59)

    def copy(self) -> "BoundState":
        return replace(self)

    def toggle_unbounded(self) -> None:
        self.unbounded = not self.unbounded
        self.focus = "day"

    def move_day(self, delta: int) -> None:
        current = date(self.year, self.month, self.day)
        current = date.fromordinal(current.toordinal() + delta)
        self.year, self.month, self.day = current.year, current.month, current.day

    def change_month(self, delta: int) -> None:
        self.year, self.month = shift_month(self.year, self.month, delta)
        self.day = clamp_day(self.year, self.month, self.day)

    def cycle_focus(self, delta: int) -> None:
        index = FOCUS_ORDER.index(self.focus) if self.focus in FOCUS_ORDER else 0
        self.focus = FOCUS_ORDER[(index + delta) % len(FOCUS_ORDER)]

    def nudge(self, delta: int) -> None:
        if self.unbounded:
            return
        if self.focus == "day":
            self.move_day(delta)
            return
        limits = {"hour": 24, "minute": 60, "second": 60}
        field_name = self.focus
        value = getattr(self, field_name)
        setattr(self, field_name, (value + delta) % limits[field_name])

    def local_datetime(self) -> datetime | None:
        if self.unbounded:
            return None
        return datetime(
            self.year,
            self.month,
            self.day,
            self.hour,
            self.minute,
            self.second,
        )

    def to_utc(self, *, as_end: bool = False):
        local = self.local_datetime()
        if local is None:
            return None
        # Default / whole-day end 23:59:59 covers the same closed day as
        # the old date-only input (23:59:59.999999).
        if as_end and (self.hour, self.minute, self.second) == (23, 59, 59):
            stamp = f"{self.year:04d}-{self.month:02d}-{self.day:02d}"
            return parse_user_datetime(stamp, end_of_day=True)
        stamp = local.strftime("%Y-%m-%d %H:%M:%S")
        return parse_user_datetime(stamp, end_of_day=False)

    def summary(self) -> str:
        if self.unbounded:
            return "不限制"
        return (
            f"{self.year:04d}-{self.month:02d}-{self.day:02d} "
            f"{self.hour:02d}:{self.minute:02d}:{self.second:02d}"
        )


@dataclass
class RangeEditorState:
    start: BoundState = field(default_factory=BoundState.start_default)
    end: BoundState = field(default_factory=BoundState.end_default)
    active: str = "start"  # start | end

    def current(self) -> BoundState:
        return self.start if self.active == "start" else self.end

    def switch_side(self, side: str | None = None) -> None:
        if side in ("start", "end"):
            self.active = side
            return
        self.active = "end" if self.active == "start" else "start"

    def validate(self) -> str | None:
        start = self.start.to_utc()
        end = self.end.to_utc(as_end=True)
        if start and end and start > end:
            return "开始时间晚于结束时间。"
        return None

    def result(self):
        error = self.validate()
        if error:
            raise ValueError(error)
        return self.start.to_utc(), self.end.to_utc(as_end=True)


def month_grid(year: int, month: int) -> list[list[int | None]]:
    weeks: list[list[int | None]] = []
    for week in calendar.Calendar(firstweekday=6).monthdayscalendar(year, month):
        weeks.append([day or None for day in week])
    return weeks


def render_month(state: BoundState) -> str:
    lines = [f"{state.year:04d}-{state.month:02d}", " 日   一   二   三   四   五   六"]
    for week in month_grid(state.year, state.month):
        cells = []
        for day in week:
            if day is None:
                cells.append("    ")
            elif day == state.day and not state.unbounded:
                cells.append(f"[{day:2d}]")
            else:
                cells.append(f" {day:2d} ")
        lines.append("".join(cells))
    return "\n".join(lines)


def render_time(state: BoundState) -> str:
    parts = []
    values = {
        "hour": f"{state.hour:02d}",
        "minute": f"{state.minute:02d}",
        "second": f"{state.second:02d}",
    }
    labels = (("hour", "时"), ("minute", "分"), ("second", "秒"))
    for key, label in labels:
        text = values[key]
        if not state.unbounded and state.focus == key:
            text = f"[{text}]"
        parts.append(f"{label}{text}")
    focus = "日期" if state.focus == "day" else {"hour": "时", "minute": "分", "second": "秒"}[state.focus]
    return "  ".join(parts) + f"    当前调节：{focus}"
