"""Tests for geo.py helpers."""

import sqlite3

import pytest

from readsbstats import geo


class TestDestinationPoint:
    REC_LAT = 52.24199
    REC_LON = 21.02872

    def test_north_increases_latitude(self):
        lat, lon = geo.destination_point(self.REC_LAT, self.REC_LON, 0.0, 100.0)
        assert lat > self.REC_LAT

    def test_north_longitude_unchanged(self):
        lat, lon = geo.destination_point(self.REC_LAT, self.REC_LON, 0.0, 100.0)
        assert lon == pytest.approx(self.REC_LON, abs=0.01)

    def test_east_increases_longitude(self):
        lat, lon = geo.destination_point(self.REC_LAT, self.REC_LON, 90.0, 100.0)
        assert lon > self.REC_LON

    def test_east_latitude_approx_unchanged(self):
        lat, lon = geo.destination_point(self.REC_LAT, self.REC_LON, 90.0, 100.0)
        # Great-circle east at high latitude curves slightly; latitude changes < 0.05°
        assert lat == pytest.approx(self.REC_LAT, abs=0.05)

    def test_south_decreases_latitude(self):
        lat, lon = geo.destination_point(self.REC_LAT, self.REC_LON, 180.0, 100.0)
        assert lat < self.REC_LAT

    def test_roundtrip_distance(self):
        for bearing in (0, 45, 90, 135, 180, 225, 270, 315):
            for dist in (50.0, 200.0, 450.0):
                dest_lat, dest_lon = geo.destination_point(
                    self.REC_LAT, self.REC_LON, float(bearing), dist
                )
                measured = geo.haversine_nm(self.REC_LAT, self.REC_LON, dest_lat, dest_lon)
                assert measured == pytest.approx(dist, rel=1e-4), (
                    f"bearing={bearing} dist={dist}: got {measured}"
                )

    def test_zero_distance_returns_origin(self):
        lat, lon = geo.destination_point(self.REC_LAT, self.REC_LON, 45.0, 0.0)
        assert lat == pytest.approx(self.REC_LAT, abs=1e-9)
        assert lon == pytest.approx(self.REC_LON, abs=1e-9)

    def test_antimeridian_wrap(self):
        # Start near 179°E, go 200 nm east along the equator — 200 nm is
        # 3.3333° of arc, so the longitude wraps past 180° to -177.669°.
        lat, lon = geo.destination_point(0.0, 179.0, 90.0, 200.0)
        assert lat == pytest.approx(0.0, abs=1e-9)
        assert lon == pytest.approx(-177.66891, abs=1e-4)


# ---------------------------------------------------------------------------
# Audit-13 Phase 6: direct tests for haversine_nm + bearing
#
# Previously only exercised indirectly via `TestDestinationPoint`. The
# audit (untested-public-surfaces section) called out the lack of
# compass-point coverage on `bearing` and zero direct tests on
# `haversine_nm`.
# ---------------------------------------------------------------------------

class TestHaversineNm:
    def test_identical_points_zero(self):
        assert geo.haversine_nm(52.2, 21.0, 52.2, 21.0) == pytest.approx(0.0, abs=1e-9)

    def test_one_degree_lat_at_equator_is_60_nm(self):
        # 1° of latitude is ~60 nm everywhere (great-circle definition).
        d = geo.haversine_nm(0.0, 0.0, 1.0, 0.0)
        assert d == pytest.approx(60.0, abs=0.5)

    def test_one_degree_lon_at_equator_is_60_nm(self):
        d = geo.haversine_nm(0.0, 0.0, 0.0, 1.0)
        assert d == pytest.approx(60.0, abs=0.5)

    def test_one_degree_lon_at_high_latitude_shrinks(self):
        # cos(60°) ≈ 0.5 → 1° lon ≈ 30 nm at 60°N.
        d = geo.haversine_nm(60.0, 0.0, 60.0, 1.0)
        assert d == pytest.approx(30.0, abs=0.5)

    def test_symmetry(self):
        # Distance is order-independent.
        a = geo.haversine_nm(52.2, 21.0, 30.1, -10.5)
        b = geo.haversine_nm(30.1, -10.5, 52.2, 21.0)
        assert a == pytest.approx(b, rel=1e-9)

    def test_antipodal_is_half_earth_circumference(self):
        # π × EARTH_RADIUS_NM = π × 3440.065 ≈ 10807.28 nm.
        import math
        d = geo.haversine_nm(0.0, 0.0, 0.0, 180.0)
        assert d == pytest.approx(math.pi * geo.EARTH_RADIUS_NM, abs=0.1)

    def test_pole_to_pole_is_half_earth_circumference(self):
        import math
        d = geo.haversine_nm(90.0, 0.0, -90.0, 0.0)
        assert d == pytest.approx(math.pi * geo.EARTH_RADIUS_NM, abs=0.5)

    def test_known_distance_warsaw_london(self):
        # Warsaw -> London Heathrow is about 791 NM (+/- 5).
        d = geo.haversine_nm(52.225, 20.940, 51.477, -0.461)
        assert 786 < d < 796

    def test_antimeridian_crossing_is_short(self):
        # lon 179 -> -179 is 2 degrees of arc at the equator (~120 NM), not 358.
        d = geo.haversine_nm(0.0, 179.0, 0.0, -179.0)
        assert d == pytest.approx(120.0, abs=0.5)

    def test_all_longitudes_converge_at_pole(self):
        assert geo.haversine_nm(90.0, 45.0, 90.0, -135.0) == pytest.approx(0.0, abs=0.01)

    def test_collector_reexports_geo_implementation(self):
        # collector.haversine_nm is an alias, not a second implementation.
        from readsbstats import collector
        assert collector.haversine_nm is geo.haversine_nm


class TestBearing:
    REC_LAT = 52.24199
    REC_LON = 21.02872

    def test_due_north_is_zero(self):
        b = geo.bearing(self.REC_LAT, self.REC_LON, self.REC_LAT + 1.0, self.REC_LON)
        assert b == pytest.approx(0.0, abs=0.5)

    def test_due_east_is_90(self):
        b = geo.bearing(self.REC_LAT, self.REC_LON, self.REC_LAT, self.REC_LON + 1.0)
        assert b == pytest.approx(90.0, abs=0.5)

    def test_due_south_is_180(self):
        b = geo.bearing(self.REC_LAT, self.REC_LON, self.REC_LAT - 1.0, self.REC_LON)
        assert b == pytest.approx(180.0, abs=0.5)

    def test_due_west_is_270(self):
        b = geo.bearing(self.REC_LAT, self.REC_LON, self.REC_LAT, self.REC_LON - 1.0)
        assert b == pytest.approx(270.0, abs=0.5)

    def test_northeast_in_first_quadrant(self):
        # Equal lat + lon deltas put the destination NE-ish. At 52°N the
        # cos(lat) factor shrinks the effective east displacement, so the
        # initial bearing is < 45° (more north than east). Just check it
        # falls in the right quadrant.
        b = geo.bearing(self.REC_LAT, self.REC_LON, self.REC_LAT + 1.0, self.REC_LON + 1.0)
        assert 0.0 < b < 90.0

    def test_southwest_in_third_quadrant(self):
        b = geo.bearing(self.REC_LAT, self.REC_LON, self.REC_LAT - 1.0, self.REC_LON - 1.0)
        assert 180.0 < b < 270.0

    def test_always_normalised_to_0_360(self):
        # Pick a few destinations covering all quadrants; bearing must
        # never be negative or ≥ 360 (the (… + 360) % 360 normalisation
        # is the only guard).
        for dest_lat, dest_lon in (
            (60.0, 10.0), (40.0, 30.0), (10.0, -20.0), (-30.0, -45.0),
        ):
            b = geo.bearing(self.REC_LAT, self.REC_LON, dest_lat, dest_lon)
            assert 0.0 <= b < 360.0

    def test_destination_point_roundtrip(self):
        # Inverse of destination_point: dest at bearing B from origin
        # must report initial bearing B back from origin.
        for expected in (15.0, 75.0, 135.0, 200.0, 285.0, 350.0):
            dest_lat, dest_lon = geo.destination_point(
                self.REC_LAT, self.REC_LON, expected, 200.0
            )
            measured = geo.bearing(self.REC_LAT, self.REC_LON, dest_lat, dest_lon)
            assert measured == pytest.approx(expected, abs=1.0), (
                f"bearing={expected} → measured={measured}"
            )


class TestBearingSql:
    """A2611-37: bearing_sql must keep the fraction (SQLite ``%`` is integer)."""

    REC_LAT = 52.24199
    REC_LON = 21.02872
    # All four quadrants; (52.3, 23.0) gives a fractional bearing ~89.6 deg.
    POINTS = [(53.5, 22.0), (51.0, 23.5), (50.0, 18.0), (54.0, 19.0),
              (52.3, 23.0), (52.24199, 21.5)]

    @staticmethod
    def _conn():
        c = sqlite3.connect(":memory:")
        return c

    def test_named_params_match_python_bearing(self):
        c = self._conn()
        expr = geo.bearing_sql(":lat", ":lon")
        for lat, lon in self.POINTS:
            got = c.execute(
                f"SELECT {expr}",
                {"lat": lat, "lon": lon, "rlat": self.REC_LAT, "rlon": self.REC_LON},
            ).fetchone()[0]
            want = geo.bearing(self.REC_LAT, self.REC_LON, lat, lon)
            assert 0.0 <= got < 360.0
            assert abs(got - want) < 1e-9, (lat, lon, got, want)

    def test_fractional_bearing_is_not_floored(self):
        c = self._conn()
        expr = geo.bearing_sql(":lat", ":lon")
        got = c.execute(
            f"SELECT {expr}",
            {"lat": 52.3, "lon": 23.0, "rlat": self.REC_LAT, "rlon": self.REC_LON},
        ).fetchone()[0]
        assert got != int(got)

    def test_positional_params_order_unchanged(self):
        # backfill_bearing binds [rlon, rlat, rlat, rlon] positionally.
        c = self._conn()
        for lat, lon in self.POINTS:
            expr = geo.bearing_sql(str(lat), str(lon), "?", "?")
            assert expr.count("?") == 4
            got = c.execute(
                f"SELECT {expr}",
                [self.REC_LON, self.REC_LAT, self.REC_LAT, self.REC_LON],
            ).fetchone()[0]
            want = geo.bearing(self.REC_LAT, self.REC_LON, lat, lon)
            assert abs(got - want) < 1e-9, (lat, lon, got, want)
