"""``date=`` / ``date_to=`` span the next LOCAL midnight, not +86400 s (A2611-15).

Europe/Warsaw: 2026-10-25 is a 25-hour day (DST ends), 2026-03-29 a 23-hour day
(DST starts). A fixed +86400 end misassigns flights near midnight on those days.
"""
from __future__ import annotations

from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from readsbstats import cache, config, enrichment, web
from readsbstats.api import _deps
from tests._helpers import make_db


@pytest.fixture(autouse=True)
def setup(monkeypatch, tz):
    tz("Europe/Warsaw")
    conn = make_db()
    enrichment.clear_cache()
    monkeypatch.setattr(_deps, "_db", conn)
    monkeypatch.setattr(config, "PREWARM_MAP_CACHE", False)
    cache._cache.clear()
    with TestClient(web.app, raise_server_exceptions=True,
                    headers={"X-Requested-With": "XMLHttpRequest"}) as c:
        TestFlightsDateDst.client = c
        TestFlightsDateDst.conn = conn
        yield
    conn.close()


def _local(y, mo, d, h, mi) -> int:
    return int(datetime(y, mo, d, h, mi).timestamp())   # naive = host-local


def _insert(conn, icao, first_seen):
    conn.execute(
        "INSERT INTO flights (icao_hex, callsign, first_seen, last_seen, "
        "max_distance_nm, total_positions, adsb_positions, mlat_positions, "
        "primary_source, lat_min, lat_max, lon_min, lon_max) "
        "VALUES (?, 'LOT123', ?, ?, 100.0, 10, 9, 1, 'adsb', 0, 0, 0, 0)",
        (icao, first_seen, first_seen + 600),
    )
    conn.commit()


def _icaos(r) -> list[str]:
    assert r.status_code == 200
    return [f["icao_hex"] for f in r.json()["flights"]]


class TestFlightsDateDst:
    client: TestClient
    conn = None

    def test_25_hour_day_late_flight_belongs_to_that_day(self):
        _insert(self.conn, "aa0001", _local(2026, 10, 25, 23, 30))
        assert _icaos(self.client.get("/api/flights?date=2026-10-25")) == ["aa0001"]
        assert _icaos(self.client.get("/api/flights?date=2026-10-26")) == []

    def test_25_hour_day_date_to_is_inclusive_of_late_flight(self):
        _insert(self.conn, "aa0001", _local(2026, 10, 25, 23, 30))
        assert _icaos(self.client.get("/api/flights?date_to=2026-10-25")) == ["aa0001"]
        assert _icaos(self.client.get("/api/flights?date_to=2026-10-24")) == []

    def test_23_hour_day_next_day_flight_excluded(self):
        _insert(self.conn, "aa0002", _local(2026, 3, 30, 0, 30))
        assert _icaos(self.client.get("/api/flights?date=2026-03-29")) == []
        assert _icaos(self.client.get("/api/flights?date=2026-03-30")) == ["aa0002"]

    def test_23_hour_day_date_to_excludes_next_day_flight(self):
        _insert(self.conn, "aa0002", _local(2026, 3, 30, 0, 30))
        assert _icaos(self.client.get("/api/flights?date_to=2026-03-29")) == []

    @pytest.mark.parametrize("param,value", [
        ("date", "9999-12-31"), ("date_to", "9999-12-31"),
        ("date", "0001-01-01"), ("date_from", "0001-01-01"),
    ])
    def test_out_of_range_date_is_not_a_server_error(self, param, value):
        """`9999-12-31` + 1 day overflows `datetime`, and year 1's local
        midnight has no epoch (`datetime(1,1,1).timestamp()` raises): both
        must be a 400, not a 500."""
        r = self.client.get(f"/api/flights?{param}={value}")
        assert r.status_code == 400, r.text
        assert "out of range" in r.json()["detail"]
