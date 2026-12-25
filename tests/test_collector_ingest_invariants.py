"""Flight aggregates and dedupe state that a wrong refactor of the ingest path
would silently corrupt (gaps found by the 2026-12-25 mutation run)."""
from __future__ import annotations

import time

import pytest

from readsbstats import config, database, geo
from tests._helpers import insert_position, make_db
from tests.test_collector import _PollHarness


def _bearing(lat, lon):
    return geo.bearing(config.RECEIVER_LAT, config.RECEIVER_LON, lat, lon)


def _distance(lat, lon):
    return geo.haversine_nm(config.RECEIVER_LAT, config.RECEIVER_LON, lat, lon)


class TestIngestInvariants(_PollHarness):
    def _flight(self):
        return self.conn.execute("SELECT * FROM flights").fetchone()

    def test_mlat_spike_is_measured_from_the_last_valid_speed(self):
        """200 kts at t, 210 a minute later, then 400 only 5 s after that: the
        jump is judged over those 5 s, not over the whole flight."""
        t0 = time.time() - 100
        for dt, gs, lat in ((0, 200, 52.0), (60, 210, 52.055), (65, 400, 52.06)):
            self._poll([{"hex": "aaaaaa", "lat": lat, "lon": 21.0, "seen_pos": 0,
                         "gs": gs, "type": "mlat"}], now=t0 + dt)
        speeds = [r["gs"] for r in self.conn.execute(
            "SELECT gs FROM positions ORDER BY ts")]
        assert speeds == [2000, 2100, None]
        assert self._flight()["max_gs"] == 210

    def test_bearing_belongs_to_the_farthest_fix(self):
        far = (config.RECEIVER_LAT + 0.10, config.RECEIVER_LON)
        farther = (config.RECEIVER_LAT + 0.12, config.RECEIVER_LON + 0.02)
        near = (config.RECEIVER_LAT + 0.08, config.RECEIVER_LON - 0.02)
        t0 = time.time() - 200
        for i, (lat, lon) in enumerate((far, farther, near)):
            self._poll([{"hex": "aaaaaa", "lat": lat, "lon": lon, "seen_pos": 0}],
                       now=t0 + 60 * i)
        row = self._flight()
        assert row["total_positions"] == 3
        assert row["max_distance_nm"] == pytest.approx(_distance(*farther))
        assert row["max_distance_bearing"] == pytest.approx(_bearing(*farther))

    def test_bounding_box_covers_every_fix(self):
        """The extremes are neither the first nor the last fix."""
        fixes = [(52.00, 21.00), (52.05, 20.95), (51.98, 21.05), (52.01, 21.01)]
        t0 = time.time() - 300
        for i, (lat, lon) in enumerate(fixes):
            self._poll([{"hex": "aaaaaa", "lat": lat, "lon": lon, "seen_pos": 0}],
                       now=t0 + 80 * i)
        row = self._flight()
        assert row["total_positions"] == 4
        assert (row["lat_min"], row["lat_max"]) == (51.98, 52.05)
        assert (row["lon_min"], row["lon_max"]) == (20.95, 21.05)

    def test_undone_squawk_alert_is_sent_by_the_next_poll(self, monkeypatch):
        """An open flight starts squawking 7700, but its ingest fails late. The
        alert is undone with it, so the flight must not count as notified."""
        from readsbstats import collector
        fix = {"hex": "aaaaaa", "lat": 52.0, "lon": 21.0, "seen_pos": 0}
        now = time.time() - 30
        self._poll([fix], now=now)

        orig = collector._ingest_aircraft

        def late_fail(*a):
            orig(*a)
            raise ValueError("late failure")
        monkeypatch.setattr(collector, "_ingest_aircraft", late_fail)
        self._poll([fix | {"squawk": "7700"}], now=now + 5)
        assert collector._squawk_notified == set()

        monkeypatch.setattr(collector, "_ingest_aircraft", orig)
        self._poll([fix | {"squawk": "7700"}], now=now + 10)
        collector._drain_notifications(timeout=2.0)
        assert len(self.calls["sqk"]) == 1


def test_purge_recomputes_the_farthest_bearing_and_box(monkeypatch):
    """A flight crossing the retention cutoff: the aggregates come from the
    surviving fixes, and the bearing from the farthest of them."""
    from readsbstats import collector
    monkeypatch.setattr(config, "RETENTION_DAYS", 1)
    conn = make_db()
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('rollups_ready', '1')")
    now = int(time.time())
    cutoff = now - 86400
    fid = conn.execute(
        "INSERT INTO flights (icao_hex, first_seen, last_seen, total_positions, "
        "max_distance_nm, max_distance_bearing, lat_min, lat_max, lon_min, lon_max) "
        "VALUES ('aaaaaa', ?, ?, 4, 999, 1, 0, 90, 0, 90)",
        (cutoff - 100, cutoff + 300)).lastrowid
    lat0, lon0 = config.RECEIVER_LAT, config.RECEIVER_LON
    kept = [(lat0 + 0.1, lon0), (lat0 + 0.3, lon0 + 0.1), (lat0 + 0.05, lon0 - 0.2)]
    insert_position(conn, fid, cutoff - 100, lat=lat0 + 1, lon=lon0 + 1)
    for i, (lat, lon) in enumerate(kept):
        insert_position(conn, fid, cutoff + 100 * (i + 1), lat=lat, lon=lon)
    conn.commit()

    collector._purge(conn)

    row = conn.execute("SELECT * FROM flights").fetchone()
    far = kept[1]
    assert row["total_positions"] == 3
    assert row["max_distance_nm"] == pytest.approx(_distance(*far), abs=0.01)
    assert row["max_distance_bearing"] == pytest.approx(_bearing(*far), abs=0.01)
    assert row["lat_min"] == pytest.approx(lat0 + 0.05)
    assert row["lat_max"] == pytest.approx(lat0 + 0.3)
    assert row["lon_min"] == pytest.approx(lon0 - 0.2)
    assert row["lon_max"] == pytest.approx(lon0 + 0.1)
    conn.close()


def test_enrichment_backfill_never_overwrites_a_feed_value(tmp_path):
    """Only NULL columns are filled: the feed's registration or type stays even
    when aircraft_db disagrees."""
    path = str(tmp_path / "h.db")
    database.init_db(path)
    conn = database.connect(path)
    conn.execute("INSERT INTO aircraft_db (icao_hex, registration, type_code) "
                 "VALUES ('aabbcc', 'DB-REG', 'DBTY')")
    conn.execute("INSERT INTO flights (icao_hex, first_seen, last_seen, registration) "
                 "VALUES ('aabbcc', 1, 2, 'FEED-REG')")
    conn.execute("INSERT INTO flights (icao_hex, first_seen, last_seen, aircraft_type) "
                 "VALUES ('aabbcc', 3, 4, 'FEED')")
    conn.commit()
    database._backfill_flights_enrichment(path)
    rows = conn.execute("SELECT registration, aircraft_type FROM flights ORDER BY id")
    assert [tuple(r) for r in rows] == [("FEED-REG", "DBTY"), ("DB-REG", "FEED")]
    conn.close()
