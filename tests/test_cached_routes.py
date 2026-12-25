"""Flights whose callsign route is already cached get it when they close, and
old ones once in the background (A2612-50)."""
from __future__ import annotations

import logging
import time

import pytest

from readsbstats import collector, config, database, route_enricher
from tests.test_collector import _PollHarness

DAY = 86400


def _cache(conn, callsign, origin, dest, age_days=1):
    conn.execute(
        "INSERT INTO callsign_routes (callsign, origin_icao, dest_icao, fetched_at) "
        "VALUES (?,?,?,?)", (callsign, origin, dest, int(time.time()) - age_days * DAY))


def _flight(conn, callsign, origin=None, dest=None):
    return conn.execute(
        "INSERT INTO flights (icao_hex, callsign, first_seen, last_seen, origin_icao, dest_icao) "
        "VALUES ('aabbcc', ?, 1, 2, ?, ?)", (callsign, origin, dest)).lastrowid


def _routes(conn):
    return [tuple(r) for r in conn.execute(
        "SELECT origin_icao, dest_icao FROM flights ORDER BY id")]


class TestRouteAtClose(_PollHarness):
    def _fly_and_close(self, **fix):
        now = time.time() - 10
        base = {"hex": "aaaaaa", "lat": 52.0, "lon": 21.0, "seen_pos": 0,
                "flight": "LOT123"} | fix
        self._poll([base], now=now)
        self._poll([base | {"lat": 52.001}], now=now + 5)
        collector._active["aaaaaa"]["last_seen"] -= config.FLIGHT_GAP_SEC + 60
        self._poll([])
        assert collector._active == {}

    def test_fresh_route_is_copied(self):
        _cache(self.conn, "LOT123", "EPWA", "EGLL")
        self._fly_and_close()
        assert _routes(self.conn) == [("EPWA", "EGLL")]

    def test_half_known_route_is_copied(self):
        _cache(self.conn, "LOT123", None, "EGLL")
        self._fly_and_close()
        assert _routes(self.conn) == [(None, "EGLL")]

    @pytest.mark.parametrize("entry", [
        ("LOT123", None, None, 1),                              # known to have none
        ("LOT123", "EPWA", "EGLL", config.ROUTE_CACHE_DAYS + 1),    # expired: refetched
        ("LOT999", "EPWA", "EGLL", 1),                          # other callsign
    ], ids=["negative", "expired", "other"])
    def test_no_usable_entry(self, entry):
        _cache(self.conn, *entry)
        self._fly_and_close()
        assert _routes(self.conn) == [(None, None)]

    def test_known_route_is_kept(self, monkeypatch):
        monkeypatch.setattr(config, "MIN_POSITIONS_KEEP", 1)
        _cache(self.conn, "LOT123", "EPWA", "EGLL")
        now = time.time() - 10
        self._poll([{"hex": "aaaaaa", "lat": 52.0, "lon": 21.0, "seen_pos": 0,
                     "flight": "LOT123"}], now=now)
        fid = self._count("SELECT id FROM flights")
        other = _flight(self.conn, "LOT123")
        self.conn.execute("UPDATE flights SET origin_icao = 'LKPR' WHERE id = ?", (fid,))
        self.conn.commit()
        with self.conn:
            collector._close_flight(self.conn, "aaaaaa")
        rows = {r["id"]: (r["origin_icao"], r["dest_icao"]) for r in self.conn.execute(
            "SELECT id, origin_icao, dest_icao FROM flights")}
        assert rows == {fid: ("LKPR", None), other: (None, None)}


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = str(tmp_path / "h.db")
    database.init_db(path)
    monkeypatch.setattr(route_enricher.time, "sleep", lambda s: None)
    monkeypatch.setattr(route_enricher, "_BACKFILL_ID_STEP", 2)
    conn = database.connect(path)
    yield path, conn
    conn.close()


class TestBackfill:
    def test_fills_every_empty_flight_once_and_changes_nothing_else(self, db):
        path, conn = db
        _cache(conn, "LOT123", "EPWA", "EGLL")
        _cache(conn, "NEG1", None, None)
        for args in (("LOT123",), ("LOT123", "LKPR", "EDDF"), ("LOT123", "LKPR"),
                     ("NEG1",), (None,), ("LOT123",)):
            _flight(conn, *args)
        conn.commit()
        route_enricher.backfill_cached_routes(path)
        assert _routes(conn) == [("EPWA", "EGLL"), ("LKPR", "EDDF"), ("LKPR", None),
                                 (None, None), (None, None), ("EPWA", "EGLL")]

        # Runs once: a flight added later is the collector's business.
        _flight(conn, "LOT123")
        conn.commit()
        route_enricher.backfill_cached_routes(path)
        assert _routes(conn)[-1] == (None, None)

    def test_empty_database(self, db):
        path, conn = db
        route_enricher.backfill_cached_routes(path)
        assert conn.execute("SELECT COUNT(*) FROM meta WHERE key = ?",
                            (route_enricher._BACKFILL_META_KEY,)).fetchone()[0] == 1

    def test_failure_is_logged_and_repeated_on_the_next_start(self, db, monkeypatch, caplog):
        path, conn = db
        _cache(conn, "LOT123", "EPWA", "EGLL")
        for _ in range(3):
            _flight(conn, "LOT123")
        conn.commit()
        real = route_enricher.copy_cached_route

        def fail_second(conn, first, last):
            if first > 1:
                raise RuntimeError("boom")
            return real(conn, first, last)
        monkeypatch.setattr(route_enricher, "copy_cached_route", fail_second)
        with caplog.at_level(logging.ERROR, logger="route_enricher"):
            route_enricher.backfill_cached_routes(path)
        assert any("runs again" in r.getMessage() for r in caplog.records)
        assert _routes(conn) == [("EPWA", "EGLL")] * 2 + [(None, None)]
        monkeypatch.setattr(route_enricher, "copy_cached_route", real)
        route_enricher.backfill_cached_routes(path)
        assert _routes(conn) == [("EPWA", "EGLL")] * 3

    def test_is_part_of_the_background_migrations(self, db):
        path, conn = db
        _cache(conn, "LOT123", "EPWA", "EGLL")
        _flight(conn, "LOT123")
        conn.commit()
        database.run_background_migrations(path)
        assert _routes(conn) == [("EPWA", "EGLL")]


@pytest.mark.parametrize("stored, route, expected", [
    ((None, None), ("EPWA", "EGLL"), ("EPWA", "EGLL")),
    (("EPWA", None), ("EPWA", "EGLL"), ("EPWA", "EGLL")),       # completes the gap
    ((None, "EGLL"), ("EPWA", "EGLL"), ("EPWA", "EGLL")),
    (("EPWA", None), ("LKPR", "EGLL"), ("EPWA", None)),         # another route
    ((None, "EGLL"), ("EPWA", "EDDF"), (None, "EGLL")),
    (("EPWA", "EGLL"), ("LKPR", "EDDF"), ("EPWA", "EGLL")),     # history stays
    (("EPWA", None), (None, "EGLL"), ("EPWA", "EGLL")),
])
def test_new_route_fills_gaps_but_never_rewrites_history(db, stored, route, expected):
    _, conn = db
    _flight(conn, "LOT123", *stored)
    route_enricher._apply_to_flights(
        conn, "LOT123", {"origin_icao": route[0], "dest_icao": route[1]})
    assert _routes(conn) == [expected]
