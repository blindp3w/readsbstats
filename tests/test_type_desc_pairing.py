"""A2611-R15: ``type_desc`` is paired with the type code shown next to it.

``_deps._ENRICH_DESC`` used to be ``COALESCE(adb.type_desc, axo.type_desc, '')``
while the shown type is ``COALESCE(f.aircraft_type, adb.type_code,
axo.type_code)``: a flight row typed B738 on an airframe whose aircraft_db row
says A320 rendered "B738" with "Airbus A320".  Every list/stats surface now shows
the description only when its source row carries the shown type code.
"""
import csv
import io

import pytest
from fastapi.testclient import TestClient

from readsbstats import cache, config, enrichment, web
from readsbstats.api import _deps, stats
from tests._helpers import make_db

_T = 1_700_000_000
_ctx: dict = {}


@pytest.fixture(autouse=True)
def setup(monkeypatch, tz):
    tz("UTC")
    conn = make_db()
    enrichment.clear_cache()
    monkeypatch.setattr(_deps, "_db", conn)
    monkeypatch.setattr(config, "PREWARM_MAP_CACHE", False)
    monkeypatch.setattr(stats.time, "time", lambda: _T)
    monkeypatch.setattr(config, "DB_PATH", "/tmp/__nonexistent_type_desc_db__.db")
    monkeypatch.setattr(config, "RECEIVER_LAT", 52.2)
    monkeypatch.setattr(config, "RECEIVER_LON", 21.0)
    cache._cache.clear()
    with TestClient(web.app, raise_server_exceptions=True,
                    headers={"X-Requested-With": "XMLHttpRequest"}) as c:
        _ctx["client"] = c
        _ctx["conn"] = conn
        yield
    cache._cache.clear()
    conn.close()


def _flight(icao, aircraft_type=None, *, first_seen=_T - 3600, last_seen=None):
    cur = _ctx["conn"].execute(
        "INSERT INTO flights (icao_hex, callsign, registration, aircraft_type, "
        "first_seen, last_seen, max_distance_nm, total_positions, adsb_positions, "
        "mlat_positions, primary_source, lat_min, lat_max, lon_min, lon_max) "
        "VALUES (?, 'LOT1', NULL, ?, ?, ?, 10.0, 10, 10, 0, 'adsb', 0, 0, 0, 0)",
        (icao, aircraft_type, first_seen, last_seen or first_seen + 600),
    )
    _ctx["conn"].commit()
    return cur.lastrowid


def _adb(icao, type_code, type_desc, flags=0):
    _ctx["conn"].execute(
        "INSERT INTO aircraft_db (icao_hex, registration, type_code, type_desc, flags) "
        "VALUES (?, NULL, ?, ?, ?)", (icao, type_code, type_desc, flags))
    _ctx["conn"].commit()


def _axo(icao, type_code, type_desc):
    _ctx["conn"].execute(
        "INSERT INTO adsbx_overrides (icao_hex, flags, registration, type_code, "
        "type_desc, first_seen, last_seen) VALUES (?, 0, NULL, ?, ?, ?, ?)",
        (icao, type_code, type_desc, _T, _T))
    _ctx["conn"].commit()


def _stats():
    return stats._compute_stats_sync(None, None)


def _get(url):
    r = _ctx["client"].get(url)
    assert r.status_code == 200, r.text
    return r


# ---------------------------------------------------------------------------
# Flights list / detail / CSV
# ---------------------------------------------------------------------------

class TestFlightSurfaces:
    def test_list_mismatched_desc_blank(self):
        _flight("aa0001", "B738")
        _adb("aa0001", "A320", "Airbus A320")
        row = _get("/api/flights").json()["flights"][0]
        assert row["aircraft_type"] == "B738"
        assert row["type_desc"] == ""

    def test_detail_mismatched_desc_blank(self):
        fid = _flight("aa0001", "B738")
        _adb("aa0001", "A320", "Airbus A320")
        d = _get(f"/api/flights/{fid}").json()["flight"]
        assert d["aircraft_type"] == "B738"
        assert d["type_desc"] == ""

    def test_csv_mismatched_desc_blank(self):
        _flight("aa0001", "B738")
        _adb("aa0001", "A320", "Airbus A320")
        rows = list(csv.DictReader(io.StringIO(_get("/api/flights/export.csv").text)))
        i = _deps._CSV_COLS.index("type_desc")
        r = rows[0]
        assert r[_deps._CSV_COLS[i - 1]] == "B738"
        assert r[_deps._CSV_COLS[i]] == ""

    # -- no-regression ------------------------------------------------------

    def test_matching_types_keep_desc(self):          # no-regression
        _flight("aa0001", "A320")
        _adb("aa0001", "A320", "Airbus A320")
        assert _get("/api/flights").json()["flights"][0]["type_desc"] == "Airbus A320"

    def test_null_flight_type_uses_adb_desc(self):    # no-regression
        _flight("aa0001", None)
        _adb("aa0001", "A320", "Airbus A320")
        row = _get("/api/flights").json()["flights"][0]
        assert (row["aircraft_type"], row["type_desc"]) == ("A320", "Airbus A320")

    def test_only_axo_matches_shown_type(self):       # axo desc, adb mismatched
        _flight("aa0001", "B738")
        _adb("aa0001", "A320", "Airbus A320")
        _axo("aa0001", "B738", "Boeing 737-800")
        row = _get("/api/flights").json()["flights"][0]
        assert (row["aircraft_type"], row["type_desc"]) == ("B738", "Boeing 737-800")

    def test_axo_of_another_type_is_not_used_either(self):
        # Neither source describes the shown type: the override's description
        # of a third type must not ride along.
        _flight("aa0001", "B738")
        _adb("aa0001", "A320", "Airbus A320")
        _axo("aa0001", "A20N", "Airbus A320neo")
        row = _get("/api/flights").json()["flights"][0]
        assert (row["aircraft_type"], row["type_desc"]) == ("B738", "")

    def test_no_type_anywhere_keeps_adb_desc(self):   # IS semantics, old behaviour
        _flight("aa0001", None)
        _adb("aa0001", None, "MK27")
        assert _get("/api/flights").json()["flights"][0]["type_desc"] == "MK27"


# ---------------------------------------------------------------------------
# Stats
# ---------------------------------------------------------------------------

class TestStatsTopTypes:
    @staticmethod
    def _desc(code):
        return {t["type"]: t["type_desc"] for t in _stats()["top_aircraft_types"]}[code]

    def test_mixed_group_uses_matching_airframe(self):
        _flight("aa0001", "B738"); _adb("aa0001", "A320", "Airbus A320")
        _flight("aa0002", "B738"); _adb("aa0002", "B738", "Boeing 737-800")
        assert self._desc("B738") == "Boeing 737-800"

    def test_mismatched_only_group_blank(self):
        _flight("aa0001", "B738"); _adb("aa0001", "A320", "Airbus A320")
        assert self._desc("B738") == ""

    def test_adb_casing_preferred_over_axo(self):
        # Plain MAX(_ENRICH_DESC) would pick the axo row's "Boeing ..." (lower
        # case sorts after upper case) and flip the Stats page casing.
        _flight("aa0001", "B38M"); _adb("aa0001", "B38M", "BOEING 737 MAX 8")
        _flight("aa0002", "B38M"); _axo("aa0002", "B38M", "Boeing 737 MAX 8")
        assert self._desc("B38M") == "BOEING 737 MAX 8"

    def test_axo_only_group_uses_axo(self):           # no-regression
        _flight("aa0002", "B38M"); _axo("aa0002", "B38M", "Boeing 737 MAX 8")
        assert self._desc("B38M") == "Boeing 737 MAX 8"


class TestStatsAircraftLists:
    def test_new_aircraft_mismatch_blank(self):
        _flight("aa0001", "B738"); _adb("aa0001", "A320", "Airbus A320")
        items = _stats()["new_aircraft"]["items"]
        assert (items[0]["aircraft_type"], items[0]["type_desc"]) == ("B738", "")

    def test_new_aircraft_match_keeps_desc(self):     # no-regression
        _flight("aa0001", None); _adb("aa0001", "A320", "Airbus A320")
        items = _stats()["new_aircraft"]["items"]
        assert (items[0]["aircraft_type"], items[0]["type_desc"]) == ("A320", "Airbus A320")

    def test_frequent_aircraft_mismatch_blank(self):
        _flight("aa0001", "B738"); _adb("aa0001", "A320", "Airbus A320")
        row = _stats()["frequent_aircraft"][0]
        assert (row["aircraft_type"], row["type_desc"]) == ("B738", "")

    def test_frequent_aircraft_match_keeps_desc(self):  # no-regression
        _flight("aa0001", "A320"); _adb("aa0001", "A320", "Airbus A320")
        row = _stats()["frequent_aircraft"][0]
        assert (row["aircraft_type"], row["type_desc"]) == ("A320", "Airbus A320")

    def test_frequent_aircraft_type_and_desc_from_same_row(self):
        # Latest flight carries A320 (matches adb); an earlier one B738.
        _flight("aa0001", "B738", first_seen=_T - 7200)
        _flight("aa0001", "A320", first_seen=_T - 3600)
        _adb("aa0001", "A320", "Airbus A320")
        row = _stats()["frequent_aircraft"][0]
        assert (row["aircraft_type"], row["type_desc"]) == ("A320", "Airbus A320")


# ---------------------------------------------------------------------------
# Flagged gallery + aircraft identity
# ---------------------------------------------------------------------------

class TestAircraftSurfaces:
    def test_flagged_gallery_mismatch_blank(self):
        _flight("aa0001", "B738")
        _adb("aa0001", "A320", "Airbus A320", flags=config.FLAG_MILITARY)
        a = _get("/api/aircraft/flagged").json()["aircraft"][0]
        assert (a["aircraft_type"], a["type_desc"]) == ("B738", "")

    def test_flagged_gallery_type_photo_follows_shown_type(self):
        # The card shows B738; its type-photo fallback must be the B738 one,
        # as on the aircraft page (R12b), not the aircraft_db type's.
        _flight("aa0001", "B738")
        _adb("aa0001", "A320", "Airbus A320", flags=config.FLAG_MILITARY)
        for tc in ("B738", "A320"):
            _ctx["conn"].execute(
                "INSERT INTO type_photos VALUES (?,?,?,?,?,?)",
                (tc, f"https://t.plnspttrs.net/{tc}.jpg", None, None, "Zed", _T))
        _ctx["conn"].commit()
        a = _get("/api/aircraft/flagged").json()["aircraft"][0]
        assert a["aircraft_type"] == "B738"
        assert a["is_type_photo"] is True
        assert a["thumbnail_url"] == "https://t.plnspttrs.net/B738.jpg"

    def test_flagged_gallery_match_keeps_desc(self):  # no-regression
        _flight("aa0001", "A320")
        _adb("aa0001", "A320", "Airbus A320", flags=config.FLAG_MILITARY)
        a = _get("/api/aircraft/flagged").json()["aircraft"][0]
        assert (a["aircraft_type"], a["type_desc"]) == ("A320", "Airbus A320")

    def test_identity_no_type_anywhere_keeps_adb_desc(self):
        _flight("aa0001", None)
        _adb("aa0001", None, "MK27")
        info = _get("/api/aircraft/aa0001/flights").json()["aircraft_info"]
        assert info["type_code"] is None
        assert info["type_desc"] == "MK27"
