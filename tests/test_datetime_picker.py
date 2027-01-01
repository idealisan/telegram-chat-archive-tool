"""Unit tests for the keyboard date/time range editor."""

import sys
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / ".venv/lib/python3.12/site-packages"))

from datetime_picker import BoundState, RangeEditorState, days_in_month  # noqa: E402
from utils import datetime_in_range, parse_user_datetime  # noqa: E402


class BoundStateTests(unittest.TestCase):
    def test_defaults_cover_the_local_day(self):
        today = date(2024, 5, 1)
        start = BoundState.start_default(today)
        end = BoundState.end_default(today)
        self.assertEqual(start.summary(), "2024-05-01 00:00:00")
        self.assertEqual(end.summary(), "2024-05-01 23:59:59")
        start_utc = start.to_utc()
        end_utc = end.to_utc(as_end=True)
        self.assertEqual(start_utc, parse_user_datetime("2024-05-01"))
        self.assertEqual(end_utc, parse_user_datetime("2024-05-01", end_of_day=True))
        noon = parse_user_datetime("2024-05-01 12:00:00")
        self.assertTrue(datetime_in_range(noon, start_utc, end_utc))
        self.assertTrue(datetime_in_range(end_utc, start_utc, end_utc))

    def test_unbounded_toggle_clears_the_bound(self):
        bound = BoundState.start_default(date(2024, 5, 1))
        bound.toggle_unbounded()
        self.assertTrue(bound.unbounded)
        self.assertIsNone(bound.to_utc())
        bound.toggle_unbounded()
        self.assertFalse(bound.unbounded)
        self.assertIsNotNone(bound.to_utc())

    def test_month_change_clamps_invalid_day(self):
        bound = BoundState.start_default(date(2024, 1, 31))
        bound.change_month(1)
        self.assertEqual((bound.year, bound.month, bound.day), (2024, 2, 29))
        self.assertEqual(bound.day, days_in_month(2024, 2))

    def test_time_nudge_wraps(self):
        bound = BoundState.start_default(date(2024, 5, 1))
        bound.focus = "hour"
        bound.nudge(-1)
        self.assertEqual(bound.hour, 23)
        bound.focus = "minute"
        bound.minute = 59
        bound.nudge(1)
        self.assertEqual(bound.minute, 0)


class RangeEditorTests(unittest.TestCase):
    def test_default_result_is_whole_local_day(self):
        state = RangeEditorState(
            start=BoundState.start_default(date(2024, 5, 1)),
            end=BoundState.end_default(date(2024, 5, 1)),
        )
        date_from, date_to = state.result()
        self.assertEqual(date_from, parse_user_datetime("2024-05-01"))
        self.assertEqual(date_to, parse_user_datetime("2024-05-01", end_of_day=True))

    def test_one_open_end_is_allowed(self):
        state = RangeEditorState(
            start=BoundState.start_default(date(2024, 5, 1)),
            end=BoundState.end_default(date(2024, 5, 1)),
        )
        state.start.toggle_unbounded()
        date_from, date_to = state.result()
        self.assertIsNone(date_from)
        self.assertIsNotNone(date_to)

    def test_rejects_start_after_end(self):
        state = RangeEditorState(
            start=BoundState.start_default(date(2024, 5, 3)),
            end=BoundState.end_default(date(2024, 5, 1)),
        )
        self.assertEqual(state.validate(), "开始时间晚于结束时间。")
        with self.assertRaises(ValueError):
            state.result()

    def test_tab_switches_active_side(self):
        state = RangeEditorState()
        self.assertEqual(state.active, "start")
        state.switch_side()
        self.assertEqual(state.active, "end")
        self.assertIs(state.current(), state.end)


if __name__ == "__main__":
    unittest.main()
