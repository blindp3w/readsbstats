"""Tests for /map page and /api/map/snapshot endpoint."""

import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from readsbstats import config, enrichment, web
from readsbstats import cache
from readsbstats.api import _deps
from readsbstats.api import map as map_mod


# ---------------------------------------------------------------------------
# Fixtures (match test_web.py conventions)
# ---------------------------------------------------------------------------

from tests._helpers import insert_position, make_db  # noqa: E402 — kept under section header


@pytest.fixture()
def db_conn():
    conn = make_db()
    enrichment.clear_cache()
    yield conn
    conn.close()


@pytest.fixture()
def client(db_conn, monkeypatch):
    monkeypatch.setattr(_deps, "_db", db_conn)
    cache._cache.clear()
    with TestClient(web.app, raise_server_exceptions=True) as c:
        yield c


class TestNoPrewarmerInTests:
    def test_client_does_not_start_map_prewarmer(self, client):
        """The conftest autouse fixture turns PREWARM_MAP_CACHE off, so the
        lifespan of a TestClient must not leave a live prewarmer thread."""
        assert config.PREWARM_MAP_CACHE is False
        t = cache._prewarmer_thread
        assert t is None or not t.is_alive()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def insert_flight_with_position(
    conn, *, icao="aabbcc", ts_offset=0, lat=52.1, lon=21.0,
    alt_baro=35000, gs=450.0, track=90.0, source_type="adsb_icao",
):
    """Insert a flight with one position at now + ts_offset."""
    now = int(time.time())
    fid = conn.execute(
        """
        INSERT INTO flights
            (icao_hex, callsign, registration, aircraft_type, first_seen, last_seen,
             total_positions, primary_source, lat_min, lat_max, lon_min, lon_max)
        VALUES (?,?,?,?,?,?,?,?,0,0,0,0)
        """,
        (icao, "TST123", "SP-TST", "B738", now, now + 3600, 1, "adsb"),
    ).lastrowid
    pos_ts = now + ts_offset
    insert_position(conn, fid, pos_ts, lat=lat, lon=lon, alt_baro=alt_baro,
                    gs=gs, track=track, source_type=source_type)
    conn.commit()
    return fid


# ---------------------------------------------------------------------------
# Tests: heatmap/coverage served from the daily rollups (Phase 2).
# Cache interplay: the `client` fixture clears cache._cache per test, and
# each test issues a single GET per window, so no stale heatmap:{window} /
# coverage:{window} entries can leak between tests.
# ---------------------------------------------------------------------------

def _set_rollups_ready(conn):
    conn.execute("INSERT INTO meta(key, value) VALUES('rollups_ready', '1')")


class TestHeatmapFromRollups:
    def test_all_window_reads_grid_daily(self, client, db_conn):
        db_conn.execute(
            "INSERT INTO grid_daily(scale, day, lat_b, lon_b, w) VALUES (10, 100, 522, 210, 8)")
        db_conn.execute(
            "INSERT INTO grid_daily(scale, day, lat_b, lon_b, w) VALUES (10, 101, 522, 210, 2)")
        # decoy at fine scale — 30d/all must NOT read scale=100
        db_conn.execute(
            "INSERT INTO grid_daily(scale, day, lat_b, lon_b, w) VALUES (100, 100, 5220, 2100, 99)")
        _set_rollups_ready(db_conn)
        db_conn.commit()
        r = client.get("/api/map/heatmap?window=all")
        assert r.status_code == 200
        body = r.json()
        assert body["count"] == 10
        assert body["points"] == [[52.2, 21.0, 10.0]]   # gain × 10/10

    def test_two_cells_normalised_against_densest(self, client, db_conn):
        """Two cells with different summed weights → intensities scale
        against the densest cell (10 → gain, 5 → gain/2)."""
        # cell A: 8 + 2 across two days = 10
        db_conn.execute(
            "INSERT INTO grid_daily(scale, day, lat_b, lon_b, w) VALUES (10, 100, 522, 210, 8)")
        db_conn.execute(
            "INSERT INTO grid_daily(scale, day, lat_b, lon_b, w) VALUES (10, 101, 522, 210, 2)")
        # cell B: 5
        db_conn.execute(
            "INSERT INTO grid_daily(scale, day, lat_b, lon_b, w) VALUES (10, 100, 523, 211, 5)")
        _set_rollups_ready(db_conn)
        db_conn.commit()
        body = client.get("/api/map/heatmap?window=all").json()
        assert body["count"] == 15
        points = sorted(body["points"], key=lambda p: p[2])
        assert points == [[52.3, 21.1, 5.0], [52.2, 21.0, 10.0]]

    def test_7d_window_uses_fine_scale_and_day_cutoff(self, client, db_conn):
        now_day = int(time.time()) // 86400
        db_conn.execute(
            "INSERT INTO grid_daily(scale, day, lat_b, lon_b, w) VALUES (100, ?, 5220, 2100, 5)",
            (now_day,))
        db_conn.execute(  # too old — outside 7d
            "INSERT INTO grid_daily(scale, day, lat_b, lon_b, w) VALUES (100, ?, 5220, 2100, 7)",
            (now_day - 30,))
        _set_rollups_ready(db_conn)
        db_conn.commit()
        body = client.get("/api/map/heatmap?window=7d").json()
        assert body["count"] == 5

    def test_falls_back_to_raw_when_not_ready(self, client, db_conn):
        """No rollups_ready flag → legacy raw scan answers (covers the
        deploy→backfill-complete gap)."""
        db_conn.execute(
            "INSERT INTO flights (icao_hex, first_seen, last_seen) VALUES ('abc123', 1, 2)")
        fid = db_conn.execute("SELECT id FROM flights").fetchone()[0]
        insert_position(db_conn, fid, 1, lat=52.2, lon=21.0,
                        source_type="adsb_icao")
        db_conn.commit()
        body = client.get("/api/map/heatmap?window=all").json()
        assert body["count"] == 1

    def test_24h_stays_raw_even_when_ready(self, client, db_conn):
        """24h keeps exact rolling semantics — it must NEVER read grid_daily,
        even after the rollups_ready flag is set."""
        insert_flight_with_position(db_conn, lat=52.2, lon=21.0)
        # decoy rollup rows at both scales — must be invisible to 24h
        db_conn.execute(
            "INSERT INTO grid_daily(scale, day, lat_b, lon_b, w) VALUES (100, 100, 5220, 2100, 99)")
        db_conn.execute(
            "INSERT INTO grid_daily(scale, day, lat_b, lon_b, w) VALUES (10, 100, 522, 210, 99)")
        _set_rollups_ready(db_conn)
        db_conn.commit()
        body = client.get("/api/map/heatmap?window=24h").json()
        assert body["count"] == 1


class TestHeatmapGridIndependentWeights:
    """Weights are normalised against the densest 0.1° cell for every window,
    scaled by _HEATMAP_GAIN, so a coarse 0.1° point carries the same heat as
    the fine 0.01° points it replaces. Before, each grid was normalised to its
    own densest cell and the 30d/all heatmap rendered ~9x fainter than 7d."""

    # One 0.1° cell (522/210) split into fine cells 6 + 4, a second one with 5.
    FINE = [(5220, 2100, 6), (5221, 2101, 4), (5240, 2120, 5)]
    COARSE = [(522, 210, 10), (524, 212, 5)]

    def _seed(self, conn, scale, cells):
        day = int(time.time()) // 86400
        for lat_b, lon_b, w in cells:
            conn.execute(
                "INSERT INTO grid_daily(scale, day, lat_b, lon_b, w) VALUES (?, ?, ?, ?, ?)",
                (scale, day, lat_b, lon_b, w))
        _set_rollups_ready(conn)
        conn.commit()

    def test_coarse_densest_cell_gets_gain(self, client, db_conn):
        from readsbstats.api import map as api_map
        self._seed(db_conn, 10, self.COARSE)
        body = client.get("/api/map/heatmap?window=30d").json()
        w = sorted(p[2] for p in body["points"])
        assert w == pytest.approx([api_map._HEATMAP_GAIN / 2, api_map._HEATMAP_GAIN])

    def test_fine_cells_normalised_against_coarse_max(self, client, db_conn):
        from readsbstats.api import map as api_map
        self._seed(db_conn, 100, self.FINE)
        body = client.get("/api/map/heatmap?window=7d").json()
        got = {(p[0], p[1]): p[2] for p in body["points"]}
        g = api_map._HEATMAP_GAIN
        assert got == pytest.approx({
            (52.2, 21.0): g * 6 / 10, (52.21, 21.01): g * 4 / 10, (52.4, 21.2): g * 5 / 10})

    def test_total_heat_matches_across_grids(self, client, db_conn):
        """Same samples at both scales → same summed weight (what MapLibre's
        additive kernel turns into rendered heat)."""
        self._seed(db_conn, 100, self.FINE)
        day = int(time.time()) // 86400
        for lat_b, lon_b, w in self.COARSE:
            db_conn.execute(
                "INSERT INTO grid_daily(scale, day, lat_b, lon_b, w) VALUES (10, ?, ?, ?, ?)",
                (day, lat_b, lon_b, w))
        db_conn.commit()
        fine = client.get("/api/map/heatmap?window=7d").json()["points"]
        coarse = client.get("/api/map/heatmap?window=30d").json()["points"]
        assert sum(p[2] for p in fine) == pytest.approx(sum(p[2] for p in coarse))

    def test_24h_raw_path_uses_coarse_max(self, client, db_conn):
        from readsbstats.api import map as api_map
        # 3 samples in fine cell 52.20/21.00 and 1 in 52.21/21.01: one 0.1° cell of 4
        for i, (lat, lon) in enumerate([(52.2, 21.0)] * 3 + [(52.21, 21.01)]):
            insert_flight_with_position(db_conn, icao=f"aa{i:04x}", lat=lat, lon=lon)
        body = client.get("/api/map/heatmap?window=24h").json()
        got = sorted(p[2] for p in body["points"])
        g = api_map._HEATMAP_GAIN
        assert got == pytest.approx([g * 1 / 4, g * 3 / 4])


class TestCoverageFromRollups:
    def test_rebuckets_1deg_to_10deg(self, client, db_conn):
        """1° rollup buckets 123/127 share 10° bucket 12 (max wins, 120 nm);
        131 lands alone in bucket 13. Every other bucket collapses to the
        receiver."""
        from readsbstats import geo
        for day, bearing_b, nm in ((100, 123, 80.0), (101, 127, 120.0), (102, 131, 60.0)):
            db_conn.execute(
                "INSERT INTO coverage_daily(day, bearing_b, max_nm) VALUES (?, ?, ?)",
                (day, bearing_b, nm))
        _set_rollups_ready(db_conn)
        db_conn.commit()
        body = client.get("/api/map/coverage?window=all").json()
        assert body["max_range_nm"] == 120.0
        polygon = body["polygon"]
        assert len(polygon) == 36
        assert polygon[12] == pytest.approx(list(geo.destination_point(
            config.RECEIVER_LAT, config.RECEIVER_LON, 120.0, 120.0)))
        assert polygon[13] == pytest.approx(list(geo.destination_point(
            config.RECEIVER_LAT, config.RECEIVER_LON, 130.0, 60.0)))
        receiver = [config.RECEIVER_LAT, config.RECEIVER_LON]
        for i, point in enumerate(polygon):
            if i not in (12, 13):
                assert point == pytest.approx(receiver)

    def test_30d_window_applies_day_cutoff(self, client, db_conn):
        now_day = int(time.time()) // 86400
        db_conn.execute(
            "INSERT INTO coverage_daily(day, bearing_b, max_nm) VALUES (?, 45, 90.0)",
            (now_day,))
        db_conn.execute(  # too old — outside 30d
            "INSERT INTO coverage_daily(day, bearing_b, max_nm) VALUES (?, 45, 250.0)",
            (now_day - 90,))
        _set_rollups_ready(db_conn)
        db_conn.commit()
        body = client.get("/api/map/coverage?window=30d").json()
        assert body["max_range_nm"] == 90.0

    def test_falls_back_to_raw_when_not_ready(self, client, db_conn):
        from readsbstats import geo
        lat, lon = geo.destination_point(
            config.RECEIVER_LAT, config.RECEIVER_LON, 45.0, 100.0)
        insert_flight_with_position(db_conn, lat=lat, lon=lon)
        body = client.get("/api/map/coverage?window=all").json()
        assert body["max_range_nm"] == pytest.approx(100.0, rel=0.01)

    def test_24h_stays_raw_even_when_ready(self, client, db_conn):
        """24h must never read coverage_daily, even after rollups_ready."""
        from readsbstats import geo
        lat, lon = geo.destination_point(
            config.RECEIVER_LAT, config.RECEIVER_LON, 45.0, 100.0)
        insert_flight_with_position(db_conn, lat=lat, lon=lon)
        db_conn.execute(  # decoy — would dominate if 24h read the rollup
            "INSERT INTO coverage_daily(day, bearing_b, max_nm) VALUES (100, 45, 999.0)")
        _set_rollups_ready(db_conn)
        db_conn.commit()
        body = client.get("/api/map/coverage?window=24h").json()
        assert body["max_range_nm"] == pytest.approx(100.0, rel=0.01)


class TestDoubleCheckedCacheInsideLock:
    """Heatmap/coverage use double-checked locking: a request that queued on the
    per-window lock must re-read the cache once it gets the lock and return the
    value the previous holder computed, rather than recomputing."""

    @pytest.fixture(autouse=True)
    def setup(self):
        cache._cache.clear()
        yield
        cache._cache.clear()

    @staticmethod
    def _populating_lock(key, payload):
        """Async-context-manager lock stand-in: acquiring it simulates another
        request finishing its computation and filling the cache while we waited."""
        class _Lock:
            entered = 0
            async def __aenter__(self_inner):
                _Lock.entered += 1
                cache._set_cache(key, payload)
            async def __aexit__(self_inner, *exc):
                return False
        return _Lock

    @pytest.mark.parametrize("kind,handler_name,lock_name,compute_name", [
        ("heatmap", "api_map_heatmap", "_heatmap_lock", "_compute_heatmap_sync"),
        ("coverage", "api_map_coverage", "_coverage_lock", "_compute_coverage_sync"),
    ])
    def test_cache_filled_while_waiting_for_lock_skips_recompute(
            self, monkeypatch, kind, handler_name, lock_name, compute_name):
        from readsbstats.api import map as api_map
        from tests._helpers import run_async

        payload = {"points": [[1.0, 2.0, 1.0]], "window": "7d", "count": 3,
                   "from": "other-request"}
        key = f"{kind}:7d"
        lock_cls = self._populating_lock(key, payload)
        monkeypatch.setattr(cache, lock_name, lambda window: lock_cls())

        def must_not_run(window):
            raise AssertionError("compute ran despite a filled cache")

        monkeypatch.setattr(api_map, compute_name, must_not_run)

        result = run_async(getattr(api_map, handler_name)(window="7d"))

        assert result is payload
        assert lock_cls.entered == 1   # it did go through the lock path

    @pytest.mark.parametrize("kind,handler_name,compute_name", [
        ("heatmap", "api_map_heatmap", "_compute_heatmap_sync"),
        ("coverage", "api_map_coverage", "_compute_coverage_sync"),
    ])
    def test_cold_cache_computes_once_and_stores(
            self, monkeypatch, kind, handler_name, compute_name):
        """Counterpart: with nothing cached the lock path computes, stores the
        result, and a second call is served from the cache."""
        from readsbstats.api import map as api_map
        from tests._helpers import run_async

        calls = []

        def fake_compute(window):
            calls.append(window)
            return {"window": window, "n": len(calls)}

        monkeypatch.setattr(api_map, compute_name, fake_compute)
        first = run_async(getattr(api_map, handler_name)(window="30d"))
        second = run_async(getattr(api_map, handler_name)(window="30d"))
        assert first == second == {"window": "30d", "n": 1}
        assert calls == ["30d"]


# ---------------------------------------------------------------------------
# Tests: /api/map/snapshot
# (The /map Jinja page was deleted at v2.0.0 cutover; the React SPA at
#  /v2/map owns the live-map UI. The /live compat redirect → /v2/map is
#  tested in test_web.py::TestCompatRedirects.)
# ---------------------------------------------------------------------------

class TestBasemap:
    """/api/map/basemap — raster tile URLs for the CARTO Dark Matter basemap.
    CARTO now serves an "API KEY REQUIRED" placeholder to keyless requests, so
    the key (RSBS_CARTO_API_KEY) is appended server-side when configured."""

    def test_keyless_returns_legacy_subdomain_urls(self, client, monkeypatch):
        monkeypatch.setattr(config, "CARTO_API_KEY", "")
        r = client.get("/api/map/basemap")
        assert r.status_code == 200
        body = r.json()
        assert body["keyed"] is False
        assert body["tiles"] == [
            f"https://{s}.basemaps.cartocdn.com/dark_all/{{z}}/{{x}}/{{y}}.png"
            for s in "abcd"
        ]

    def test_keyed_appends_key_to_documented_endpoint(self, client, monkeypatch):
        monkeypatch.setattr(config, "CARTO_API_KEY", "abc123_DEF-456")
        body = client.get("/api/map/basemap").json()
        assert body["keyed"] is True
        assert body["tiles"] == [
            "https://basemaps.cartocdn.com/rastertiles/dark_all/{z}/{x}/{y}.png"
            "?key=abc123_DEF-456"
        ]

    def test_every_tile_host_allowed_by_nginx_csp(self, client, monkeypatch):
        """MapLibre fetch()es raster tiles, so each tile host must be in both
        img-src and connect-src. A CSP `https://*.x` wildcard does NOT match
        the bare host `x` — the keyed endpoint needs its own entry."""
        import re
        from pathlib import Path
        from urllib.parse import urlsplit

        conf = (Path(__file__).resolve().parents[1] / "nginx-readsbstats.conf").read_text()
        csp = re.search(r'Content-Security-Policy\s+"([^"]+)"', conf).group(1)
        directives = {
            d.split()[0]: d.split()[1:] for d in (p.strip() for p in csp.split(";")) if d
        }

        def allowed(host: str, sources: list[str]) -> bool:
            for src in sources:
                if not src.startswith("https://"):
                    continue
                pat = src[len("https://"):]
                if pat.startswith("*.") and host.endswith(pat[1:]) and host != pat[2:]:
                    return True
                if pat == host:
                    return True
            return False

        for key in ("", "abc123_DEF-456"):
            monkeypatch.setattr(config, "CARTO_API_KEY", key)
            for tile in client.get("/api/map/basemap").json()["tiles"]:
                host = urlsplit(tile).hostname
                for directive in ("img-src", "connect-src"):
                    assert allowed(host, directives[directive]), (
                        f"{host} not allowed by CSP {directive}"
                    )

    def test_csp_worker_src_is_self_only(self):
        """MapLibre 6's worker is a same-origin bundled asset (see
        frontend/src/lib/maplibreWorker.ts); MapLibre 5 needed `blob:`.
        Keep worker-src tight so a blob: URL can't be run as a worker."""
        import re
        from pathlib import Path

        conf = (Path(__file__).resolve().parents[1] / "nginx-readsbstats.conf").read_text()
        csp = re.search(r'Content-Security-Policy\s+"([^"]+)"', conf).group(1)
        directives = {
            d.split()[0]: d.split()[1:] for d in (p.strip() for p in csp.split(";")) if d
        }
        assert directives["worker-src"] == ["'self'"]

    def test_not_cacheable_by_shared_caches(self, client, monkeypatch):
        """The response embeds the key; keep it out of shared proxy caches."""
        monkeypatch.setattr(config, "CARTO_API_KEY", "abc123_DEF-456")
        r = client.get("/api/map/basemap")
        assert "private" in r.headers.get("cache-control", "")


class TestMapSnapshot:
    def test_live_snapshot_no_at(self, client, db_conn):
        fid = insert_flight_with_position(db_conn)
        resp = client.get("/api/map/snapshot")
        assert resp.status_code == 200
        data = resp.json()
        assert data["is_live"] is True
        assert "aircraft" in data
        assert len(data["aircraft"]) == 1
        assert data["aircraft"][0]["flight_id"] == fid

    def test_live_snapshot_position_fields(self, client, db_conn):
        insert_flight_with_position(db_conn, lat=52.5, lon=21.3, track=180.0)
        data = client.get("/api/map/snapshot").json()
        ac = data["aircraft"][0]
        assert ac["lat"] == pytest.approx(52.5)
        assert ac["lon"] == pytest.approx(21.3)
        assert ac["track"] == pytest.approx(180.0)
        assert ac["alt_baro"] == 35000
        assert "flags" in ac
        assert "trail" in ac

    def test_receiver_coords_in_response(self, client, db_conn):
        resp = client.get("/api/map/snapshot")
        data = resp.json()
        assert data["receiver_lat"] == pytest.approx(config.RECEIVER_LAT)
        assert data["receiver_lon"] == pytest.approx(config.RECEIVER_LON)

    def test_historical_snapshot_finds_aircraft(self, client, db_conn):
        now = int(time.time())
        insert_flight_with_position(db_conn, ts_offset=-300)  # position 5 min ago
        resp = client.get(f"/api/map/snapshot?at={now - 60}")
        assert resp.status_code == 200
        data = resp.json()
        assert data["is_live"] is False
        assert len(data["aircraft"]) == 1

    def test_snapshot_too_old_empty(self, client, db_conn):
        insert_flight_with_position(db_conn)
        old_ts = int(time.time()) - 7200  # 2h ago, position was ~now
        resp = client.get(f"/api/map/snapshot?at={old_ts}")
        assert resp.status_code == 200
        assert resp.json()["aircraft"] == []

    def test_future_timestamp_rejected(self, client, db_conn):
        future_ts = int(time.time()) + 300
        resp = client.get(f"/api/map/snapshot?at={future_ts}")
        assert resp.status_code == 400

    def test_beyond_history_limit_rejected(self, client, db_conn, monkeypatch):
        monkeypatch.setattr(config, "MAP_HISTORY_HOURS", 1)
        old_ts = int(time.time()) - 7201  # just over 1h
        resp = client.get(f"/api/map/snapshot?at={old_ts}")
        assert resp.status_code == 400

    def test_oldest_edge_tolerance_accepted(self, client, db_conn, monkeypatch):
        """A2612-09: `at` up to 60 s older than the limit is tolerated (mirrors
        the 60 s future tolerance) so clock skew / a second rollover at the
        oldest end of the rewind window does not return 400."""
        monkeypatch.setattr(config, "MAP_HISTORY_HOURS", 1)
        at = int(time.time()) - 3600 - 30
        resp = client.get(f"/api/map/snapshot?at={at}")
        assert resp.status_code == 200

    def test_beyond_oldest_edge_tolerance_rejected(self, client, db_conn, monkeypatch):
        monkeypatch.setattr(config, "MAP_HISTORY_HOURS", 1)
        at = int(time.time()) - 3600 - 61
        resp = client.get(f"/api/map/snapshot?at={at}")
        assert resp.status_code == 400

    def test_trail_included_by_default(self, client, db_conn):
        insert_flight_with_position(db_conn)
        data = client.get("/api/map/snapshot").json()
        assert "trail" in data["aircraft"][0]
        assert isinstance(data["aircraft"][0]["trail"], list)

    def test_trail_zero_returns_empty_list(self, client, db_conn):
        insert_flight_with_position(db_conn)
        data = client.get("/api/map/snapshot?trail=0").json()
        assert data["aircraft"][0]["trail"] == []

    def test_trail_capped_at_50(self, client, db_conn):
        """trail=100 is accepted (no 422) and capped to the 50 newest positions."""
        now = int(time.time())
        fid = insert_flight_with_position(db_conn, ts_offset=-1)  # keeps the flight in the live window
        db_conn.execute("DELETE FROM positions WHERE flight_id = ?", (fid,))
        # 60 positions, 9 s apart, all within 590 s of now (live window 600 s)
        base = now - 590
        for k in range(60):
            insert_position(db_conn, fid, base + k * 9, lat=52.0 + k * 0.001, lon=21.0,
                            alt_baro=35000, gs=450.0, track=90.0)
        db_conn.commit()
        resp = client.get("/api/map/snapshot?trail=100")
        assert resp.status_code == 200
        trail = resp.json()["aircraft"][0]["trail"]
        assert len(trail) == 50
        expected_ts = [base + k * 9 for k in range(10, 60)]  # the 50 newest, ascending
        assert [pt[2] for pt in trail] == expected_ts

    def test_multiple_aircraft(self, client, db_conn):
        insert_flight_with_position(db_conn, icao="aabbcc")
        insert_flight_with_position(db_conn, icao="ddeeff")
        data = client.get("/api/map/snapshot").json()
        assert len(data["aircraft"]) == 2

    def test_aircraft_outside_window_excluded(self, client, db_conn):
        """Position more than 600s before `at` should not appear."""
        now = int(time.time())
        insert_flight_with_position(db_conn, ts_offset=-700)  # 700s ago — outside window
        resp = client.get(f"/api/map/snapshot?at={now}")
        assert resp.status_code == 200
        assert resp.json()["aircraft"] == []

    def test_negative_trail_rejected(self, client, db_conn):
        resp = client.get("/api/map/snapshot?trail=-1")
        assert resp.status_code == 422

    def test_at_within_30s_of_now_is_live(self, client, db_conn):
        near_now = int(time.time()) - 15
        resp = client.get(f"/api/map/snapshot?at={near_now}")
        assert resp.status_code == 200
        assert resp.json()["is_live"] is True

    def test_empty_db_returns_empty_list(self, client):
        data = client.get("/api/map/snapshot").json()
        assert data["aircraft"] == []
        assert data["is_live"] is True

    def test_category_field_in_response(self, client, db_conn):
        """category must be present in each aircraft dict (may be None)."""
        insert_flight_with_position(db_conn)
        ac = client.get("/api/map/snapshot").json()["aircraft"][0]
        assert "category" in ac

    def test_sidebar_fields_in_response(self, client, db_conn):
        """Snapshot must include seconds_ago, origin_icao, dest_icao for sidebar."""
        insert_flight_with_position(db_conn)
        ac = client.get("/api/map/snapshot").json()["aircraft"][0]
        assert "seconds_ago" in ac
        assert "origin_icao" in ac
        assert "dest_icao" in ac
        assert ac["seconds_ago"] >= 0

    def test_api_live_picks_highest_ts_not_highest_id(self, client, db_conn):
        """api_live must return the latest fix by timestamp. Insert two
        positions out of ts order so rowid order and ts order disagree: the
        old ORDER BY id DESC wrongly picks the higher-rowid (lower-ts) row."""
        now = int(time.time())
        fid = db_conn.execute(
            """
            INSERT INTO flights
                (icao_hex, callsign, registration, aircraft_type, first_seen, last_seen,
                 total_positions, primary_source, lat_min, lat_max, lon_min, lon_max)
            VALUES ('aabbcc', 'TST123', 'SP-TST', 'B738', ?, ?, 2, 'adsb', 0, 0, 0, 0)
            """,
            (now, now + 3600),
        ).lastrowid
        db_conn.execute(
            "INSERT INTO active_flights (icao_hex, flight_id, last_seen) VALUES ('aabbcc', ?, ?)",
            (fid, now),
        )
        # Lower rowid, HIGHER ts — this is the correct "latest" position.
        insert_position(db_conn, fid, now, lat=52.0, lon=21.0,
                        source_type="adsb_icao")
        # Higher rowid, LOWER ts — the old ORDER BY id DESC wrongly picks this.
        insert_position(db_conn, fid, now - 50, lat=53.0, lon=20.0,
                        source_type="adsb_icao")
        db_conn.commit()
        resp = client.get("/api/live")
        assert resp.status_code == 200
        aircraft = resp.json()["aircraft"]
        assert len(aircraft) == 1
        assert aircraft[0]["lat"] == pytest.approx(52.0)


# ---------------------------------------------------------------------------
# A2612-46.4: exact day-cutoff boundary of the rollup windows. The clock is
# frozen on the map module only (never the global time module). The cutoff day
# is (T - secs) // 86400: a rollup row on that day is IN, the day before is OUT.
# (The `or 0.0` NULL branches around max_nm are unreachable — the column is
# NOT NULL — and are deliberately not tested.)
# ---------------------------------------------------------------------------

_FROZEN_T = 1_800_000_123   # deliberately not a multiple of 86400


@pytest.fixture()
def frozen_map_clock(monkeypatch):
    monkeypatch.setattr(map_mod, "time", SimpleNamespace(time=lambda: _FROZEN_T))
    return _FROZEN_T


class TestRollupWindowCutoffBoundary:
    @pytest.mark.parametrize("window,secs,scale,lat_b,lon_b", [
        ("7d", 7 * 86_400, 100, 5220, 2100),
        ("30d", 30 * 86_400, 10, 522, 210),
    ])
    def test_heatmap_cutoff_day_included_day_before_excluded(
            self, client, db_conn, frozen_map_clock, window, secs, scale, lat_b, lon_b):
        cutoff_day = (frozen_map_clock - secs) // 86400
        for day, lat_off, w in ((cutoff_day, 0, 5), (cutoff_day - 1, 7, 11)):
            db_conn.execute(
                "INSERT INTO grid_daily(scale, day, lat_b, lon_b, w) VALUES (?,?,?,?,?)",
                (scale, day, lat_b + lat_off, lon_b, w))
        _set_rollups_ready(db_conn)
        db_conn.commit()
        cache._cache.clear()
        body = client.get(f"/api/map/heatmap?window={window}").json()
        assert body["count"] == 5
        assert len(body["points"]) == 1
        assert body["points"][0][:2] == pytest.approx([lat_b / scale, lon_b / scale])

    @pytest.mark.parametrize("window,secs", [("7d", 7 * 86_400), ("30d", 30 * 86_400)])
    def test_coverage_cutoff_day_included_day_before_excluded(
            self, client, db_conn, frozen_map_clock, window, secs):
        cutoff_day = (frozen_map_clock - secs) // 86400
        db_conn.execute(
            "INSERT INTO coverage_daily(day, bearing_b, max_nm) VALUES (?, 45, 90.0)",
            (cutoff_day,))
        db_conn.execute(  # one day too old — must not count, even though larger
            "INSERT INTO coverage_daily(day, bearing_b, max_nm) VALUES (?, 135, 250.0)",
            (cutoff_day - 1,))
        _set_rollups_ready(db_conn)
        db_conn.commit()
        cache._cache.clear()
        body = client.get(f"/api/map/coverage?window={window}").json()
        assert body["max_range_nm"] == 90.0
        receiver = [config.RECEIVER_LAT, config.RECEIVER_LON]
        assert body["polygon"][13] == pytest.approx(receiver)   # bearing 135 -> bucket 13
