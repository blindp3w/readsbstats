"""Tests for readsbstats.mcp_server.timeparse (host-local time, snapped windows)."""

import os
import time
from datetime import date, datetime

import pytest

from readsbstats.mcp_server.timeparse import (
    clamp_open_end, day_bounds, parse_instant, resolve_period, to_local_iso,
)


@pytest.fixture(autouse=True)
def setup():
    original = os.environ.get("TZ")
    os.environ["TZ"] = "Europe/Warsaw"
    time.tzset()
    yield
    if original is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = original
    time.tzset()


def local(y, mo, d, h=0, mi=0, s=0):
    return int(time.mktime((y, mo, d, h, mi, s, 0, 0, -1)))


class TestDayBounds:
    def test_normal_day(self):
        a, b = day_bounds(date(2026, 1, 15))
        assert a == local(2026, 1, 15)
        assert b - a == 86400

    def test_spring_forward_is_23h(self):
        a, b = day_bounds(date(2026, 3, 29))
        assert b - a == 23 * 3600
        assert a == local(2026, 3, 29) and b == local(2026, 3, 30)

    def test_fall_back_is_25h(self):
        a, b = day_bounds(date(2026, 10, 25))
        assert b - a == 25 * 3600
        assert a == local(2026, 10, 25) and b == local(2026, 10, 26)

    def test_returns_ints(self):
        assert all(type(x) is int for x in day_bounds(date(2026, 6, 1)))


class TestClampOpenEnd:
    SLOT = 1781092800                            # 2026-06-10 12:00 UTC, a 600 s boundary in any TZ

    def test_mid_slot_goes_to_next_boundary(self):
        end = local(2026, 6, 11)
        assert clamp_open_end(end, now=self.SLOT + 203.7) == self.SLOT + 600

    def test_now_on_a_boundary_goes_one_slot_further(self):
        assert clamp_open_end(local(2026, 6, 11), now=self.SLOT) == self.SLOT + 600

    def test_end_in_the_past_is_unchanged(self):
        end = local(2026, 6, 10)                   # midnight, before now
        assert clamp_open_end(end, now=self.SLOT + 5) == end

    def test_end_below_the_boundary_is_unchanged(self):
        end = self.SLOT + 120
        assert clamp_open_end(end, now=self.SLOT + 30) == end

    def test_clock_default(self, monkeypatch):
        monkeypatch.setattr(time, "time", lambda: self.SLOT + 1)
        assert clamp_open_end(local(2026, 6, 11)) == self.SLOT + 600

    def test_returns_int(self):
        assert type(clamp_open_end(local(2026, 6, 11), now=self.SLOT + 0.5)) is int

    @pytest.mark.parametrize("day", [date(2026, 3, 29), date(2026, 10, 25)])
    def test_dst_days(self, day):
        a, b = day_bounds(day)
        for now in (a + 7, a + 3 * 3600 + 1234.5, b - 1):
            end = clamp_open_end(b, now=now)
            assert end % 600 == 0 and now < end <= b

    def test_dst_day_end_wins_when_nearer(self):
        _, b = day_bounds(date(2026, 3, 29))
        assert clamp_open_end(b, now=b - 1) == b


class TestParseInstant:
    NOW = local(2026, 6, 10, 12, 0, 0)

    def test_now(self):
        assert parse_instant("now", now=self.NOW + 0.7) == self.NOW
        assert parse_instant(" NOW ", now=self.NOW) == self.NOW

    def test_now_default_clock(self):
        assert abs(parse_instant("now") - time.time()) < 3

    def test_date_is_local_midnight(self):
        assert parse_instant("2026-06-10") == local(2026, 6, 10)

    def test_naive_datetime_is_local(self):
        assert parse_instant("2026-06-10T13:30:00") == local(2026, 6, 10, 13, 30)
        assert parse_instant("2026-06-10 13:30") == local(2026, 6, 10, 13, 30)

    def test_offset_honoured(self):
        assert parse_instant("2026-06-10T12:00:00+00:00") == local(2026, 6, 10, 14, 0)
        assert parse_instant("2026-06-10T12:00:00Z") == local(2026, 6, 10, 14, 0)
        assert parse_instant("2026-06-10T12:00:00-05:00") == local(2026, 6, 10, 19, 0)

    @pytest.mark.parametrize("s", ["", "yesterday", "2026-13-01", "10:00", "garbage", "2026-06-10T25:00"])
    def test_invalid(self, s):
        with pytest.raises(ValueError):
            parse_instant(s)


class TestResolvePeriod:
    def test_default_is_24h_snapped(self):
        now = local(2026, 6, 10, 12, 7, 31)
        frm, to = resolve_period(None, now=now)
        assert to == local(2026, 6, 10, 12, 0, 0)
        assert to - frm == 86400

    def test_snapping_same_slot_identical(self):
        a = resolve_period("24h", now=local(2026, 6, 10, 12, 0, 1))
        b = resolve_period("24h", now=local(2026, 6, 10, 12, 9, 59))
        assert a == b
        c = resolve_period("24h", now=local(2026, 6, 10, 12, 10, 0))
        assert c != a and c[1] - a[1] == 600

    def test_long_span_floors_to_hour(self):
        now = local(2026, 6, 10, 12, 47, 0)
        frm, to = resolve_period("30d", now=now)
        assert to == local(2026, 6, 10, 12, 0, 0)
        assert to - frm == 30 * 86400
        a = resolve_period("30d", now=local(2026, 6, 10, 12, 1, 0))
        b = resolve_period("30d", now=local(2026, 6, 10, 12, 59, 0))
        assert a == b

    def test_exactly_7d_uses_ten_minutes(self):
        frm, to = resolve_period("7d", now=local(2026, 6, 10, 12, 47, 0))
        assert to == local(2026, 6, 10, 12, 40, 0)
        frm, to = resolve_period("168h", now=local(2026, 6, 10, 12, 47, 0))
        assert to == local(2026, 6, 10, 12, 40, 0)
        frm, to = resolve_period("169h", now=local(2026, 6, 10, 12, 47, 0))
        assert to == local(2026, 6, 10, 12, 0, 0)

    def test_hours_and_days_bounds(self):
        assert resolve_period("1h", now=local(2026, 6, 10, 12, 0, 0))[1] - \
            resolve_period("1h", now=local(2026, 6, 10, 12, 0, 0))[0] == 3600
        resolve_period("720h")
        resolve_period("3650d")
        for bad in ("721h", "3651d", "0h", "0d"):
            with pytest.raises(ValueError):
                resolve_period(bad)

    def test_today(self):
        now = local(2026, 6, 10, 12, 7, 0)
        assert resolve_period("today", now=now) == day_bounds(date(2026, 6, 10))

    def test_yesterday_just_after_midnight(self):
        now = local(2026, 6, 10, 0, 30, 0)
        assert resolve_period("yesterday", now=now) == day_bounds(date(2026, 6, 9))
        assert resolve_period("today", now=now) == day_bounds(date(2026, 6, 10))

    def test_yesterday_across_dst(self):
        now = local(2026, 3, 30, 0, 30, 0)
        frm, to = resolve_period("yesterday", now=now)
        assert to - frm == 23 * 3600 and to == local(2026, 3, 30)

    def test_single_day(self):
        assert resolve_period("2026-03-29", now=local(2026, 6, 1)) == day_bounds(date(2026, 3, 29))

    def test_day_range_inclusive(self):
        frm, to = resolve_period("2026-03-28..2026-03-30", now=local(2026, 6, 1))
        assert frm == local(2026, 3, 28) and to == local(2026, 3, 31)
        assert to - frm == (24 + 23 + 24) * 3600

    def test_day_range_reversed_invalid(self):
        with pytest.raises(ValueError):
            resolve_period("2026-03-30..2026-03-28", now=local(2026, 6, 1))

    def test_range_across_fall_back(self):
        frm, to = resolve_period("2026-10-24..2026-10-25", now=local(2027, 1, 1))
        assert to - frm == (24 + 25) * 3600

    def test_all(self):
        assert resolve_period("all", allow_all=True) == (None, None)
        with pytest.raises(ValueError, match="all"):
            resolve_period("all")

    def test_default_param(self):
        now = local(2026, 6, 10, 12, 0, 0)
        frm, to = resolve_period(None, now=now, default="7d")
        assert to - frm == 7 * 86400

    def test_whitespace_and_case(self):
        now = local(2026, 6, 10, 12, 0, 0)
        assert resolve_period(" 24H ", now=now) == resolve_period("24h", now=now)
        assert resolve_period("Today", now=now) == resolve_period("today", now=now)

    @pytest.mark.parametrize("s", ["7w", "yesterday2", "2026-13-01", "0d", "", "-1d", "1.5d",
                                   "d", "2026-02-30", "2026-03-28..", "..2026-03-28", "abc"])
    def test_invalid(self, s):
        with pytest.raises(ValueError):
            resolve_period(s, now=local(2026, 6, 10))

    def test_max_days(self):
        now = local(2026, 6, 10, 12, 0, 0)
        resolve_period("92d", now=now, max_days=92)
        with pytest.raises(ValueError, match="period longer than 92 days; use a shorter window"):
            resolve_period("93d", now=now, max_days=92)
        with pytest.raises(ValueError, match="longer than 7 days"):
            resolve_period("2026-06-01..2026-06-09", now=now, max_days=7)
        resolve_period("2026-06-01..2026-06-07", now=now, max_days=7)

    def test_max_days_none_unbounded(self):
        resolve_period("3650d", now=local(2026, 6, 10))

    def test_future_only_rejected(self):
        now = local(2026, 6, 10, 12, 0, 0)
        with pytest.raises(ValueError, match="future"):
            resolve_period("2026-06-11", now=now)
        with pytest.raises(ValueError, match="future"):
            resolve_period("2027-01-01..2027-01-03", now=now)

    def test_future_end_partially_allowed(self):
        # a range that has already started is not "future-only"
        now = local(2026, 6, 10, 12, 0, 0)
        frm, to = resolve_period("2026-06-09..2026-06-11", now=now)
        assert frm == local(2026, 6, 9)

    def test_now_default_clock(self):
        frm, to = resolve_period("1h")
        assert to - frm == 3600 and to <= time.time()


class TestResolvePeriodNoSnap:
    """snap=False: relative windows end just after *now* so a flight seen
    seconds ago is inside the half-open [from, to) window (A2611-17)."""

    def test_short_window_ends_after_now(self):
        now = local(2026, 6, 10, 12, 7, 31)
        frm, to = resolve_period("1h", now=now, snap=False)
        assert to == now + 1 and to - frm == 3600

    def test_long_window_ends_after_now(self):
        now = local(2026, 6, 10, 12, 47, 5)
        frm, to = resolve_period("30d", now=now, snap=False)
        assert to == now + 1 and to - frm == 30 * 86400

    def test_float_now_truncated_then_plus_one(self):
        now = local(2026, 6, 10, 12, 7, 31)
        assert resolve_period("24h", now=now + 0.9, snap=False)[1] == now + 1

    def test_default_still_snaps(self):
        now = local(2026, 6, 10, 12, 7, 31)
        assert resolve_period("1h", now=now)[1] == local(2026, 6, 10, 12, 0, 0)

    def test_calendar_periods_unaffected(self):
        assert resolve_period("2026-03-29", now=local(2026, 6, 1), snap=False) == \
            day_bounds(date(2026, 3, 29))


class TestOutOfRangeDates:
    """Dates python can build but the host clock cannot (A2611-40) are
    validation errors, not OverflowError / OSError."""

    def test_max_date_single_day(self):
        with pytest.raises(ValueError, match="out of range"):
            resolve_period("9999-12-31")

    def test_max_date_in_range(self):
        with pytest.raises(ValueError, match="out of range"):
            resolve_period("2026-01-01..9999-12-31")

    def test_day_bounds_max_date(self):
        with pytest.raises(ValueError, match="out of range"):
            day_bounds(date(9999, 12, 31))

    def test_min_date_timestamp_failure(self):
        # datetime(1, 1, 1).timestamp() fails in a TZ west of UTC / east of it
        # alike ("year 0 is out of range"); the message must name the date.
        with pytest.raises(ValueError, match=r"date 0001-01-01 is out of range"):
            resolve_period("0001-01-01", now=local(2026, 6, 1))
        with pytest.raises(ValueError, match=r"date 0001-01-01 is out of range"):
            parse_instant("0001-01-01")


class TestToLocalIso:
    def test_summer(self):
        assert to_local_iso(local(2026, 6, 10, 14, 5, 6)) == "2026-06-10T14:05:06+02:00"

    def test_winter(self):
        assert to_local_iso(local(2026, 1, 10, 14, 5, 6)) == "2026-01-10T14:05:06+01:00"

    def test_float_truncated_to_seconds(self):
        assert to_local_iso(local(2026, 1, 10, 14, 5, 6) + 0.9) == "2026-01-10T14:05:06+01:00"

    def test_none(self):
        assert to_local_iso(None) is None

    def test_roundtrip(self):
        ts = local(2026, 10, 25, 2, 30, 0)
        assert datetime.fromisoformat(to_local_iso(ts)).timestamp() == ts
