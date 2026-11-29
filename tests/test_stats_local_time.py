"""/api/stats hourly / weekday / daily buckets use receiver LOCAL time (A2611-05).

SQLite ``'localtime'`` follows the process TZ, so the fixture switches it to
Europe/Warsaw. Without ``'localtime'`` a flight at 23:30 UTC lands in the
previous local day/hour.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from readsbstats import config
from readsbstats.api import _deps, stats
from tests._helpers import make_db


def _utc(y, mo, d, h, mi) -> int:
    return int(datetime(y, mo, d, h, mi, tzinfo=timezone.utc).timestamp())


@pytest.fixture(autouse=True)
def setup(monkeypatch, tz):
    tz("Europe/Warsaw")
    monkeypatch.setattr(config, "DB_PATH", "/tmp/__nonexistent_stats_db__.db")
    monkeypatch.setattr(config, "RECEIVER_LAT", 52.2)
    monkeypatch.setattr(config, "RECEIVER_LON", 21.0)
    yield


def _compute(monkeypatch, first_seen: int) -> dict:
    conn = make_db()
    conn.execute(
        "INSERT INTO flights (icao_hex, callsign, first_seen, last_seen, "
        "max_distance_nm, total_positions, adsb_positions, mlat_positions, "
        "primary_source, lat_min, lat_max, lon_min, lon_max) "
        "VALUES ('aa0001', 'LOT1', ?, ?, 10.0, 5, 5, 0, 'adsb', 0, 0, 0, 0)",
        (first_seen, first_seen + 600),
    )
    conn.commit()
    monkeypatch.setattr(_deps, "_db", conn)
    monkeypatch.setattr(stats.time, "time", lambda: float(first_seen + 3600))
    return stats._compute_stats_sync(None, None)


def _hour_counts(data) -> dict:
    return {r["hour"]: r["count"] for r in data["hourly_distribution"] if r["count"]}


def test_winter_saturday_2330_utc_is_sunday_0030_local(monkeypatch):
    # 2026-01-10 is a Saturday; 23:30 UTC = 00:30 CET on Sunday 2026-01-11.
    data = _compute(monkeypatch, _utc(2026, 1, 10, 23, 30))
    assert _hour_counts(data) == {0: 1}
    assert data["heatmap"] == [{"dow": 0, "hour": 0, "count": 1}]
    assert [d["day"] for d in data["daily_unique_aircraft"]] == ["2026-01-11"]


def test_summer_2230_utc_is_next_day_0030_local(monkeypatch):
    # 2026-07-10 is a Friday; 22:30 UTC = 00:30 CEST on Saturday 2026-07-11.
    data = _compute(monkeypatch, _utc(2026, 7, 10, 22, 30))
    assert _hour_counts(data) == {0: 1}
    assert data["heatmap"] == [{"dow": 6, "hour": 0, "count": 1}]
    assert [d["day"] for d in data["daily_unique_aircraft"]] == ["2026-07-11"]


def test_filtered_daily_unique_uses_local_date(monkeypatch):
    fs = _utc(2026, 1, 10, 23, 30)
    conn = make_db()
    conn.execute(
        "INSERT INTO flights (icao_hex, callsign, first_seen, last_seen, "
        "max_distance_nm, total_positions, adsb_positions, mlat_positions, "
        "primary_source, lat_min, lat_max, lon_min, lon_max) "
        "VALUES ('aa0001', 'LOT1', ?, ?, 10.0, 5, 5, 0, 'adsb', 0, 0, 0, 0)",
        (fs, fs + 600),
    )
    conn.commit()
    monkeypatch.setattr(_deps, "_db", conn)
    monkeypatch.setattr(stats.time, "time", lambda: float(fs + 3600))
    data = stats._compute_stats_sync(fs - 86400, fs + 86400)
    assert [d["day"] for d in data["daily_unique_aircraft"]] == ["2026-01-11"]
