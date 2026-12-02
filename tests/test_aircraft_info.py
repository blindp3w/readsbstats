"""A2611-16 (aircraft page identity follows the enrichment contract) and
A2611-45 (per-day positions in /api/stats daily_unique_aircraft)."""

import time

import pytest
from fastapi.testclient import TestClient

from readsbstats import cache, config, enrichment, icao_ranges, web
from readsbstats.api import _deps, _photos
from readsbstats.api import aircraft as aircraft_api
from tests._helpers import make_db

ANON_HEX = "b00000"   # outside every state block (is_anonymous_icao True)
_ctx: dict = {}


@pytest.fixture(autouse=True)
def setup(monkeypatch):
    conn = make_db()
    enrichment.clear_cache()
    monkeypatch.setattr(_deps, "_db", conn)
    monkeypatch.setattr(config, "PREWARM_MAP_CACHE", False)
    cache._cache.clear()
    with TestClient(web.app, raise_server_exceptions=True,
                    headers={"X-Requested-With": "XMLHttpRequest"}) as c:
        _ctx["client"] = c
        _ctx["conn"] = conn
        yield
    cache._cache.clear()
    conn.close()


def _flight(icao, *, registration=None, aircraft_type=None, first_seen=1_000_000,
            total_positions=10):
    _ctx["conn"].execute(
        "INSERT INTO flights (icao_hex, callsign, registration, aircraft_type, "
        "first_seen, last_seen, max_distance_nm, total_positions, adsb_positions, "
        "mlat_positions, primary_source, lat_min, lat_max, lon_min, lon_max) "
        "VALUES (?, 'LOT1', ?, ?, ?, ?, 10.0, ?, ?, 0, 'adsb', 0, 0, 0, 0)",
        (icao, registration, aircraft_type, first_seen, first_seen + 600,
         total_positions, total_positions),
    )
    _ctx["conn"].commit()


def _info(icao):
    r = _ctx["client"].get(f"/api/aircraft/{icao}/flights")
    assert r.status_code == 200
    return r.json()["aircraft_info"]


class TestAircraftIdentity:
    def test_anonymous_flag_computed_at_query_time(self):
        assert icao_ranges.is_anonymous_icao(ANON_HEX)
        _flight(ANON_HEX)
        assert _info(ANON_HEX)["flags"] & config.FLAG_ANONYMOUS

    def test_non_anonymous_unknown_hex_flags_zero(self):
        _flight("aabbcc")
        assert _info("aabbcc")["flags"] == 0

    def test_adsbx_override_only_identity(self):
        _flight("aa0001")
        _ctx["conn"].execute(
            "INSERT INTO adsbx_overrides (icao_hex, flags, registration, type_code, "
            "type_desc, first_seen, last_seen) VALUES ('aa0001', ?, 'N123AB', 'C130', "
            "'Hercules', 1, 2)", (config.FLAG_MILITARY,))
        _ctx["conn"].commit()
        info = _info("aa0001")
        assert info["flags"] & config.FLAG_MILITARY
        assert info["registration"] == "N123AB"
        assert info["type_code"] == "C130"
        assert info["type_desc"] == "Hercules"

    def test_flight_row_enrichment_used_without_aircraft_db(self):
        _flight("aa0002", registration="SP-XYZ", aircraft_type="A320")
        info = _info("aa0002")
        assert info["registration"] == "SP-XYZ"
        assert info["type_code"] == "A320"

    def test_flight_row_registration_wins_over_aircraft_db(self):
        _flight("aa0003", registration="SP-NEW", aircraft_type="B738")
        _ctx["conn"].execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, type_desc, flags) "
            "VALUES ('aa0003', 'SP-OLD', 'A320', 'Airbus A320', 0)")
        _ctx["conn"].commit()
        info = _info("aa0003")
        assert info["registration"] == "SP-NEW"
        assert info["type_code"] == "B738"
        # A2611-R12b: the A320 description belongs to the aircraft_db type, not
        # to the flight row's B738 — never pair them.
        assert info["type_desc"] is None

    def test_type_desc_paired_with_flight_type_from_other_airframe(self):
        _flight("aa0003", registration="SP-NEW", aircraft_type="B738")
        _ctx["conn"].execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, type_desc, flags) "
            "VALUES ('aa0003', 'SP-OLD', 'A320', 'Airbus A320', 0)")
        _ctx["conn"].execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, type_desc, flags) "
            "VALUES ('bb0001', 'SP-OTH', 'B738', 'BOEING 737-800', 0)")
        _ctx["conn"].commit()
        info = _info("aa0003")
        assert info["type_code"] == "B738"
        assert info["type_desc"] == "BOEING 737-800"

    def test_type_desc_unchanged_when_aircraft_db_type_chosen(self):
        _flight("aa0006")
        _ctx["conn"].execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, type_desc, flags) "
            "VALUES ('aa0006', 'SP-AAA', 'A320', 'Airbus A320', 0)")
        _ctx["conn"].commit()
        info = _info("aa0006")
        assert info["type_code"] == "A320"
        assert info["type_desc"] == "Airbus A320"

    def test_type_desc_falls_through_to_override_with_same_code(self):
        _flight("aa0007")
        _ctx["conn"].execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, type_desc, flags) "
            "VALUES ('aa0007', 'SP-AAA', 'C130', NULL, 0)")
        _ctx["conn"].execute(
            "INSERT INTO adsbx_overrides (icao_hex, flags, registration, type_code, "
            "type_desc, first_seen, last_seen) VALUES ('aa0007', 0, NULL, 'C130', "
            "'Hercules', 1, 2)")
        _ctx["conn"].commit()
        info = _info("aa0007")
        assert info["type_code"] == "C130"
        assert info["type_desc"] == "Hercules"

    def test_type_desc_lookup_uses_type_code_index(self):
        plan = " ".join(
            r["detail"] for r in _ctx["conn"].execute(
                "EXPLAIN QUERY PLAN " + aircraft_api._IDENTITY_SQL, ("aa0003",)))
        assert "idx_aircraft_db_type_code" in plan

    def test_latest_flight_with_value_wins(self):
        _flight("aa0004", registration="SP-OLD", first_seen=1_000_000)
        _flight("aa0004", registration="SP-NEW", first_seen=2_000_000)
        _flight("aa0004", registration=None, first_seen=3_000_000)
        assert _info("aa0004")["registration"] == "SP-NEW"

    def test_aircraft_photo_type_fallback_uses_flight_row_type(self, monkeypatch):
        _flight("aa0005", registration="SP-XYZ", aircraft_type="A320")
        seen = []

        async def no_specific(icao):
            return None

        async def record_type(type_code):
            seen.append(type_code)
            return None

        monkeypatch.setattr(_photos, "_fetch_photo", no_specific)
        monkeypatch.setattr(_photos, "_fetch_type_photo", record_type)
        r = _ctx["client"].get("/api/aircraft/aa0005/photo")
        assert r.status_code == 200
        assert seen == ["A320"]


class TestFlightPhotoTypeDesc:
    """A2611-R12b: the type-photo annotation of /api/flights/{id}/photo pairs
    type_desc with the chosen type_code (flight row first)."""

    def _flight_id(self, icao, aircraft_type):
        _flight(icao, aircraft_type=aircraft_type)
        return _ctx["conn"].execute(
            "SELECT id FROM flights WHERE icao_hex = ?", (icao,)).fetchone()["id"]

    def _seed_type_photo(self, type_code):
        now = int(time.time())
        # Negative specific row + fresh type row: answered from cache, no network.
        _ctx["conn"].execute(
            "INSERT OR REPLACE INTO photos VALUES (?,NULL,NULL,NULL,NULL,?)",
            ("aa0010", now))
        _ctx["conn"].execute(
            "INSERT INTO type_photos VALUES (?,?,NULL,NULL,'Zed',?)",
            (type_code, "https://plnspttrs.net/t.jpg", now))
        _ctx["conn"].commit()

    def test_type_desc_not_taken_from_other_type(self):
        fid = self._flight_id("aa0010", "B738")
        _ctx["conn"].execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, type_desc, flags) "
            "VALUES ('aa0010', 'SP-OLD', 'A320', 'Airbus A320', 0)")
        self._seed_type_photo("B738")
        data = _ctx["client"].get(f"/api/flights/{fid}/photo").json()
        assert data["is_type_photo"] is True
        assert data["type_code"] == "B738"
        # No B738 description known: last resort is the flight's own type code.
        assert data["type_desc"] == "B738"

    def test_type_desc_from_same_type_row(self):
        fid = self._flight_id("aa0010", "B738")
        _ctx["conn"].execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, type_desc, flags) "
            "VALUES ('aa0010', 'SP-OLD', 'A320', 'Airbus A320', 0)")
        _ctx["conn"].execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, type_desc, flags) "
            "VALUES ('bb0001', 'SP-OTH', 'B738', 'BOEING 737-800', 0)")
        self._seed_type_photo("B738")
        data = _ctx["client"].get(f"/api/flights/{fid}/photo").json()
        assert data["type_code"] == "B738"
        assert data["type_desc"] == "BOEING 737-800"

    def test_type_desc_unchanged_for_matching_aircraft_db(self):
        fid = self._flight_id("aa0010", None)
        _ctx["conn"].execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, type_desc, flags) "
            "VALUES ('aa0010', 'SP-OLD', 'A320', 'Airbus A320', 0)")
        self._seed_type_photo("A320")
        data = _ctx["client"].get(f"/api/flights/{fid}/photo").json()
        assert data["type_code"] == "A320"
        assert data["type_desc"] == "Airbus A320"


class TestStatsDailyPositions:
    def _seed(self):
        now = int(time.time())
        d1, d2 = now - 3 * 86400, now - 1 * 86400
        _flight("aa0001", first_seen=d1, total_positions=10)
        _flight("aa0002", first_seen=d1 + 60, total_positions=5)
        _flight("aa0003", first_seen=d2, total_positions=7)
        return d1, d2

    def test_unfiltered_daily_rows_carry_positions(self):
        self._seed()
        rows = _ctx["client"].get("/api/stats").json()["daily_unique_aircraft"]
        assert sorted(r["positions"] for r in rows) == [7, 15]

    def test_filtered_daily_rows_carry_positions(self):
        d1, d2 = self._seed()
        r = _ctx["client"].get(f"/api/stats?from={d1 - 10}&to={d2 + 3600}")
        rows = r.json()["daily_unique_aircraft"]
        assert sorted(x["positions"] for x in rows) == [7, 15]
