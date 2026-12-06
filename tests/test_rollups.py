"""Unit tests for the daily heatmap/coverage rollups."""
import sqlite3
import time

import pytest

from readsbstats import config, database, geo, posenc, rollups
from tests._helpers import insert_position, make_db


class TestBucket:
    def test_half_up_positive(self):
        assert rollups.bucket(52.2049, 100) == 5220   # floor(5220.49+0.5)
        assert rollups.bucket(52.2051, 100) == 5221

    def test_half_up_negative(self):
        # Must match SQL FLOOR(lat*scale + 0.5) for southern/western coords.
        assert rollups.bucket(-0.004, 100) == 0       # floor(0.1)
        assert rollups.bucket(-0.006, 100) == -1      # floor(-0.1)

    def test_bucket_sql_parity(self):
        """Python bucket() must agree with SQLite CAST(FLOOR(?*?+0.5) AS INTEGER)
        for knife-edge values across both scales.

        Two live paths hit bucket():
        - Raw-float live path: bucket(lat_float, scale) — lat/lon directly from readsb.
        - Quantized decode path: bucket(posenc.dec5(posenc.enc5(lat)), scale) — when
          positions are read back from the INTEGER-encoded v6 column. Values within
          5e-6° of a cell edge may differ by one fine cell between the two paths
          (INT quantisation error); this is accepted.
        """
        knife_edge_values = [
            52.205, -0.005, 89.995, -89.995, 179.995, -179.995,
            0.0, 52.2049, -0.006, 21.00005,
        ]
        mem = sqlite3.connect(":memory:")
        for scale in rollups.SCALES:
            for v in knife_edge_values:
                sql_result = mem.execute(
                    "SELECT CAST(FLOOR(? * ? + 0.5) AS INTEGER)", (v, scale)
                ).fetchone()[0]
                py_result = rollups.bucket(v, scale)
                assert py_result == sql_result, (
                    f"bucket({v!r}, {scale}) = {py_result!r} "
                    f"but SQL = {sql_result!r}"
                )
                # Quantized-value parity: verify the decode path (v6 INTEGER column
                # → dec5 → bucket) agrees with the SQL expression applied to the
                # encoded int projected as lat/100000.0*scale.
                enc = posenc.enc5(v)
                dec = posenc.dec5(enc)
                sql_quantized = mem.execute(
                    "SELECT CAST(FLOOR(? / 100000.0 * ? + 0.5) AS INTEGER)", (enc, scale)
                ).fetchone()[0]
                py_quantized = rollups.bucket(dec, scale)
                assert py_quantized == sql_quantized, (
                    f"quantized bucket({v!r}, {scale}): "
                    f"Python={py_quantized!r} SQL={sql_quantized!r} "
                    f"(enc={enc!r}, dec={dec!r})"
                )
        mem.close()


class TestAccumulatorFlush:
    @pytest.fixture(autouse=True)
    def setup(self):
        self.conn = make_db()
        yield
        self.conn.close()

    def test_add_and_flush_writes_both_scales(self):
        acc = rollups.RollupAccumulator()
        acc.add(ts=86400 * 100 + 5, lat=52.2, lon=21.0, dist_nm=30.0, bearing_deg=123.4)
        acc.add(ts=86400 * 100 + 10, lat=52.2, lon=21.0, dist_nm=45.0, bearing_deg=123.9)
        rollups.flush(self.conn, acc)
        rows = self.conn.execute(
            "SELECT scale, day, lat_b, lon_b, w FROM grid_daily ORDER BY scale"
        ).fetchall()
        assert [tuple(r) for r in rows] == [
            (10, 100, 522, 210, 2),
            (100, 100, 5220, 2100, 2),
        ]
        cov = self.conn.execute(
            "SELECT day, bearing_b, max_nm FROM coverage_daily"
        ).fetchall()
        assert [tuple(c) for c in cov] == [(100, 123, 45.0)]

    def test_flush_upserts_additively(self):
        for _ in range(2):
            acc = rollups.RollupAccumulator()
            acc.add(ts=86400 * 100, lat=52.2, lon=21.0, dist_nm=30.0, bearing_deg=10.0)
            rollups.flush(self.conn, acc)
        w = self.conn.execute(
            "SELECT w FROM grid_daily WHERE scale = 100"
        ).fetchone()[0]
        assert w == 2

    def test_coverage_upsert_keeps_max(self):
        for dist in (50.0, 20.0):
            acc = rollups.RollupAccumulator()
            acc.add(ts=86400 * 100, lat=52.2, lon=21.0, dist_nm=dist, bearing_deg=10.0)
            rollups.flush(self.conn, acc)
        assert self.conn.execute(
            "SELECT max_nm FROM coverage_daily"
        ).fetchone()[0] == 50.0

    def test_flush_clears_accumulator(self):
        acc = rollups.RollupAccumulator()
        acc.add(ts=86400, lat=1.0, lon=1.0, dist_nm=1.0, bearing_deg=0.0)
        rollups.flush(self.conn, acc)
        assert not acc.grid and not acc.cov

    def test_ready_flag(self):
        assert rollups.ready(self.conn) is False
        self.conn.execute(
            "INSERT INTO meta(key, value) VALUES('rollups_ready', '1')"
        )
        assert rollups.ready(self.conn) is True

    def test_flush_empty_accumulator_is_noop(self):
        """flush() on a brand-new accumulator must not raise and must write
        no rows to either rollup table."""
        rollups.flush(self.conn, rollups.RollupAccumulator())
        assert self.conn.execute("SELECT COUNT(*) FROM grid_daily").fetchone()[0] == 0
        assert self.conn.execute("SELECT COUNT(*) FROM coverage_daily").fetchone()[0] == 0



    def test_utc_day_boundary_matches_rebuild_day(self):
        """46.1: the live accumulator's ``ts // 86400`` and ``rebuild_day``'s
        ``[day*86400, (day+1)*86400)`` window must agree on the UTC day
        boundary: the last second of day D belongs to D, the first second of
        D+1 to D+1. Both days are fully in the past (no clock dependence)."""
        d = int(time.time()) // 86400 - 10
        # (ts, lat, lon): distinct cells so the two days can't be confused.
        samples = [(d * 86400 + 86399, 52.5, 21.5),
                   ((d + 1) * 86400, 53.0, 20.5)]

        # --- live path: accumulator -> flush ---
        acc = rollups.RollupAccumulator()
        for ts, lat, lon in samples:
            acc.add(ts, lat, lon,
                    dist_nm=geo.haversine_nm(RLAT, RLON, lat, lon),
                    bearing_deg=geo.bearing(RLAT, RLON, lat, lon))
        rollups.flush(self.conn, acc)
        live_grid = {(r[0], r[1], r[2], r[3]): r[4] for r in self.conn.execute(
            "SELECT scale, day, lat_b, lon_b, w FROM grid_daily")}
        assert live_grid == {
            (rollups.FINE_SCALE, d, 5250, 2150): 1,
            (rollups.COARSE_SCALE, d, 525, 215): 1,
            (rollups.FINE_SCALE, d + 1, 5300, 2050): 1,
            (rollups.COARSE_SCALE, d + 1, 530, 205): 1,
        }
        assert {r[0] for r in self.conn.execute(
            "SELECT day FROM coverage_daily")} == {d, d + 1}

        # --- repair path: same positions in a second DB, rebuild_day ---
        other = make_db()
        try:
            fid = _seed_flight(other)
            for ts, lat, lon in samples:
                insert_position(other, fid, ts, lat=lat, lon=lon)
            other.commit()
            for day in (d, d + 1):
                with other:
                    rollups.rebuild_day(other, day, RLAT, RLON, replace=True)
            for day in (d, d + 1):
                live_g, live_c = _rollup_state(self.conn, day)
                reb_g, reb_c = _rollup_state(other, day)
                assert live_g == reb_g, f"grid mismatch on day {day}"
                assert live_g, f"no live rows for day {day}"
                assert set(live_c) == set(reb_c)
                assert live_c == pytest.approx(reb_c, rel=1e-6)
        finally:
            other.close()


class TestBackfill:
    def test_backfill_matches_raw_group_by(self, tmp_path):
        path = str(tmp_path / "bf.db")
        conn = database.connect(path)
        conn.executescript(database.DDL)
        database._migrate(conn)
        # Legacy production indexes that backfill finalisation must drop —
        # a fresh DB never has them, so create them or the assertion below
        # would pass vacuously.
        conn.execute("CREATE INDEX idx_positions_ts_flight ON positions(ts, flight_id)")
        conn.execute("CREATE INDEX idx_positions_ts_lat_lon ON positions(ts, lat, lon)")
        conn.execute(
            "INSERT INTO flights (icao_hex, first_seen, last_seen) VALUES ('abc123', 0, 0)")
        fid = conn.execute("SELECT id FROM flights").fetchone()[0]
        now = int(time.time())
        # three positions across two PAST days + one with NULL coords (skipped)
        known_lat, known_lon = 52.20, 21.00
        for ts, lat, lon in [
            (now - 3 * 86400, known_lat, known_lon),
            (now - 3 * 86400 + 60, 52.21, 21.01),
            (now - 2 * 86400, 52.90, 20.50),
        ]:
            insert_position(conn, fid, ts, lat=lat, lon=lon,
                            source_type="adsb_icao")
        insert_position(conn, fid, now - 2 * 86400, source_type="mlat")
        conn.commit()
        pre = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='positions'")}
        assert {"idx_positions_ts_flight", "idx_positions_ts_lat_lon"} <= pre
        conn.close()

        rollups.backfill_and_finalize(path)

        conn = database.connect(path)
        assert rollups.ready(conn)
        assert conn.execute(
            "SELECT SUM(w) FROM grid_daily WHERE scale = 100").fetchone()[0] == 3
        assert conn.execute(
            "SELECT COUNT(*) FROM coverage_daily").fetchone()[0] >= 1
        idx = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='positions'")}
        assert "idx_positions_ts_flight" not in idx
        assert "idx_positions_ts_lat_lon" not in idx

        # Pin exact bucket placement for the known row (lat=52.20, lon=21.00):
        # scale-100 → (5220, 2100), scale-10 → (522, 210)
        expected_fine = (rollups.bucket(known_lat, rollups.FINE_SCALE),
                         rollups.bucket(known_lon, rollups.FINE_SCALE))
        assert expected_fine == (5220, 2100)
        fine_row = conn.execute(
            "SELECT lat_b, lon_b FROM grid_daily WHERE scale = ? AND lat_b = ? AND lon_b = ?",
            (rollups.FINE_SCALE, 5220, 2100)).fetchone()
        assert fine_row is not None, "Expected fine-scale bucket (5220, 2100) not found"

        # Pin backfill-SQL vs Python-twin parity for the coverage row:
        # max_nm and bearing_b for known_lat/known_lon must match geo helpers.
        expected_nm = geo.haversine_nm(
            config.RECEIVER_LAT, config.RECEIVER_LON, known_lat, known_lon)
        expected_bearing_b = int(geo.bearing(
            config.RECEIVER_LAT, config.RECEIVER_LON, known_lat, known_lon)) % 360
        cov_row = conn.execute(
            "SELECT max_nm FROM coverage_daily WHERE bearing_b = ?",
            (expected_bearing_b,)).fetchone()
        assert cov_row is not None, (
            f"No coverage row for bearing_b={expected_bearing_b}")
        assert cov_row[0] == pytest.approx(expected_nm, rel=1e-6), (
            f"coverage max_nm {cov_row[0]!r} != haversine_nm {expected_nm!r}")

        conn.close()

    def test_backfill_watermark_not_skipped_by_live_flush(self, tmp_path):
        """Regression: a live-flushed row for day D must NOT cause the backfill
        to skip day D's historical positions.

        The old `have` mechanism checked ``SELECT DISTINCT day FROM grid_daily``
        and skipped any day already in that set.  A single midnight-straddle fix
        flushed by the collector puts day D in grid_daily before the backfill
        runs — the backfill then skips all historical rows for D, and the loss
        is permanent and silent.

        The fix (watermark in meta) only advances the watermark AFTER a day's
        transaction commits, so pre-seeded rows are merged via the upsert and
        never silently dropped.
        """
        path = str(tmp_path / "wm.db")
        conn = database.connect(path)
        conn.executescript(database.DDL)
        database._migrate(conn)
        conn.execute(
            "INSERT INTO flights (icao_hex, first_seen, last_seen) VALUES ('abc123', 0, 0)")
        fid = conn.execute("SELECT id FROM flights").fetchone()[0]
        now = int(time.time())
        day_d = (now - 3 * 86400) // 86400

        # 5 historical positions on day D
        for i in range(5):
            insert_position(conn, fid, day_d * 86400 + i * 60,
                            lat=52.20, lon=21.00, source_type="adsb_icao")

        # Simulate a live-flushed straddle row for day D (COARSE and FINE scales)
        conn.execute(
            "INSERT INTO grid_daily(scale, day, lat_b, lon_b, w) VALUES (?, ?, 522, 210, 1)",
            (rollups.COARSE_SCALE, day_d))
        conn.execute(
            "INSERT INTO grid_daily(scale, day, lat_b, lon_b, w) VALUES (?, ?, 5220, 2100, 1)",
            (rollups.FINE_SCALE, day_d))
        conn.commit()
        conn.close()

        rollups.backfill_and_finalize(path)

        conn = database.connect(path)
        try:
            # Historical rows (5) must be merged with the pre-seeded row (1) = 6 total
            total = conn.execute(
                "SELECT SUM(w) FROM grid_daily WHERE scale = ?",
                (rollups.FINE_SCALE,)).fetchone()[0]
            assert total == 6, (
                f"Expected 6 (5 historical + 1 pre-seeded), got {total}. "
                "Old 'have' bug would have left only 1 (the seeded row — day skipped entirely)."
            )
            assert rollups.ready(conn)
        finally:
            conn.close()

    # -- resume / crash safety (A2611-32) ---------------------------------

    @staticmethod
    def _seed_three_days(path, watermark_first=False):
        """Create a DB with positions on today-4, today-3, today-2 (3, 4 and 5
        positions respectively) and optionally a backfill watermark at the first
        day (i.e. day 1 already done). Returns
        ``[(day, n_positions), ...]`` in ascending order."""
        conn = database.connect(path)
        conn.executescript(database.DDL)
        database._migrate(conn)
        conn.execute(
            "INSERT INTO flights (icao_hex, first_seen, last_seen) VALUES ('abc123', 0, 0)")
        fid = conn.execute("SELECT id FROM flights").fetchone()[0]
        today = int(time.time()) // 86400
        plan = [(today - 4, 3), (today - 3, 4), (today - 2, 5)]
        for day, n in plan:
            for i in range(n):
                insert_position(conn, fid, day * 86400 + 3600 + i * 60,
                                lat=52.20, lon=21.00, source_type="adsb_icao")
        if watermark_first:
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) "
                "VALUES('rollups_backfill_done_through', ?)", (str(plan[0][0]),))
        conn.commit()
        conn.close()
        return plan

    @staticmethod
    def _day_weight(conn, day):
        return conn.execute(
            "SELECT COALESCE(SUM(w), 0) FROM grid_daily WHERE scale = ? AND day = ?",
            (rollups.FINE_SCALE, day)).fetchone()[0]

    @staticmethod
    def _watermark(conn):
        row = conn.execute(
            "SELECT value FROM meta WHERE key = 'rollups_backfill_done_through'"
        ).fetchone()
        return int(row[0]) if row else None

    def test_backfill_resumes_after_watermark(self, tmp_path, monkeypatch):
        """Days at or before the stored watermark are not rebuilt; the loop
        resumes at watermark + 1 and finishes the remaining days."""
        monkeypatch.setattr(rollups.time, "sleep", lambda s: None)
        path = str(tmp_path / "resume.db")
        (d1, _), (d2, n2), (d3, n3) = self._seed_three_days(
            path, watermark_first=True)

        rollups.backfill_and_finalize(path)

        conn = database.connect(path)
        try:
            assert self._day_weight(conn, d1) == 0, "day at the watermark was rebuilt"
            assert self._day_weight(conn, d2) == n2
            assert self._day_weight(conn, d3) == n3
            assert self._watermark(conn) == d3
            assert rollups.ready(conn)
        finally:
            conn.close()

    def test_backfill_crash_mid_run_leaves_watermark_and_resumes(
            self, tmp_path, monkeypatch):
        """A failure while rebuilding day D2 rolls back D2 together with its
        watermark write (the watermark stays at D1, rollups are not ready).
        A rerun resumes at D2 and every day ends up counted exactly once."""
        monkeypatch.setattr(rollups.time, "sleep", lambda s: None)
        path = str(tmp_path / "crash.db")
        (d1, n1), (d2, n2), (d3, n3) = self._seed_three_days(path)

        original = rollups.rebuild_day

        def crashing(conn, day, *a, **kw):
            original(conn, day, *a, **kw)   # day's rows are written, then...
            if day == d2:
                raise RuntimeError("simulated crash mid-backfill")

        monkeypatch.setattr(rollups, "rebuild_day", crashing)
        rollups.backfill_and_finalize(path)   # swallows + logs the failure

        conn = database.connect(path)
        try:
            assert self._watermark(conn) == d1
            assert self._day_weight(conn, d1) == n1
            assert self._day_weight(conn, d2) == 0, "failed day was not rolled back"
            assert self._day_weight(conn, d3) == 0
            assert not rollups.ready(conn)
        finally:
            conn.close()

        monkeypatch.setattr(rollups, "rebuild_day", original)
        rollups.backfill_and_finalize(path)

        conn = database.connect(path)
        try:
            assert self._day_weight(conn, d1) == n1, "D1 double-counted on resume"
            assert self._day_weight(conn, d2) == n2
            assert self._day_weight(conn, d3) == n3
            assert self._watermark(conn) == d3
            assert rollups.ready(conn)
        finally:
            conn.close()

    def test_backfill_stops_before_first_live_day(self, tmp_path, monkeypatch):
        """A2611-38: the live accumulator flushes every poll from the first
        collector start on this version (``rollups_live_since_day``). If the
        backfill is (re)started on a later UTC day, ``today - 1`` is past that
        day, so it must stop before it instead of merging the day's positions
        on top of the rows the live path already counted."""
        monkeypatch.setattr(rollups.time, "sleep", lambda s: None)
        path = str(tmp_path / "live.db")
        conn = database.connect(path)
        conn.executescript(database.DDL)
        database._migrate(conn)
        conn.execute(
            "INSERT INTO flights (icao_hex, first_seen, last_seen) VALUES ('abc123', 0, 0)")
        fid = conn.execute("SELECT id FROM flights").fetchone()[0]
        today = int(time.time()) // 86400
        counts = {today - 4: 3, today - 3: 4, today - 2: 5, today - 1: 6}
        for day, n in counts.items():
            for i in range(n):
                insert_position(conn, fid, day * 86400 + 3600 + i * 60,
                                lat=52.20, lon=21.00, source_type="adsb_icao")
        # First live day = today-2; the live path flushed days today-2 and
        # today-1 in full (weight == number of positions).
        conn.execute(
            "INSERT INTO meta(key, value) VALUES('rollups_live_since_day', ?)",
            (str(today - 2),))
        for day in (today - 2, today - 1):
            conn.execute(
                "INSERT INTO grid_daily(scale, day, lat_b, lon_b, w) VALUES (?, ?, ?, ?, ?)",
                (rollups.FINE_SCALE, day, 5220, 2100, counts[day]))
            conn.execute(
                "INSERT INTO grid_daily(scale, day, lat_b, lon_b, w) VALUES (?, ?, ?, ?, ?)",
                (rollups.COARSE_SCALE, day, 522, 210, counts[day]))
        conn.commit()
        conn.close()

        rollups.backfill_and_finalize(path)

        conn = database.connect(path)
        try:
            assert self._day_weight(conn, today - 4) == counts[today - 4]
            assert self._day_weight(conn, today - 3) == counts[today - 3]
            assert self._day_weight(conn, today - 2) == counts[today - 2], \
                "first live day was backfilled on top of the live rows"
            assert self._day_weight(conn, today - 1) == counts[today - 1], \
                "day after the first live day was backfilled on top of the live rows"
            assert self._watermark(conn) == today - 3
            assert rollups.ready(conn)
        finally:
            conn.close()

    def test_backfill_is_idempotent(self, tmp_path):
        path = str(tmp_path / "bf2.db")
        conn = database.connect(path)
        conn.executescript(database.DDL)
        database._migrate(conn)
        conn.execute(
            "INSERT INTO flights (icao_hex, first_seen, last_seen) VALUES ('abc123', 0, 0)")
        fid = conn.execute("SELECT id FROM flights").fetchone()[0]
        insert_position(conn, fid, int(time.time()) - 2 * 86400,
                        lat=52.2, lon=21.0, source_type="adsb_icao")
        conn.commit()
        conn.close()

        rollups.backfill_and_finalize(path)
        rollups.backfill_and_finalize(path)   # short-circuits on ready flag

        conn = database.connect(path)
        try:
            assert conn.execute(
                "SELECT SUM(w) FROM grid_daily WHERE scale = 100").fetchone()[0] == 1
        finally:
            conn.close()


class TestMarkLiveStart:
    """A2611-38: ``mark_live_start`` records the first live-flush day once."""

    @pytest.fixture(autouse=True)
    def setup(self):
        self.conn = make_db()
        yield
        self.conn.close()

    def _key(self):
        row = self.conn.execute(
            "SELECT value FROM meta WHERE key = 'rollups_live_since_day'"
        ).fetchone()
        return row[0] if row else None

    def test_first_call_stores_the_day(self):
        now = 20_400 * 86400 + 12_345
        rollups.mark_live_start(self.conn, now)
        assert self._key() == "20400"

    def test_later_call_keeps_the_first_value(self):
        rollups.mark_live_start(self.conn, 20_400 * 86400 + 5)
        rollups.mark_live_start(self.conn, 20_403 * 86400 + 5)
        assert self._key() == "20400"

    def test_noop_when_ready(self):
        self.conn.execute(
            "INSERT INTO meta(key, value) VALUES('rollups_ready', '1')")
        self.conn.commit()
        rollups.mark_live_start(self.conn, 20_400 * 86400)
        assert self._key() is None

    def test_commits_without_context_manager(self):
        """Plain execute + commit: the write is visible from a second
        connection (and works on proxies that lack ``__enter__``)."""
        # make_db() is in-memory, so use a tmp-file DB for the cross-connection check.
        import tempfile, os
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "ls.db")
            c1 = database.connect(path)
            c1.executescript(database.DDL)
            database._migrate(c1)
            rollups.mark_live_start(c1, 20_400 * 86400)
            c2 = database.connect(path)
            try:
                assert c2.execute(
                    "SELECT value FROM meta WHERE key = 'rollups_live_since_day'"
                ).fetchone()[0] == "20400"
            finally:
                c2.close()
                c1.close()


class TestPruneFine:
    @pytest.fixture(autouse=True)
    def setup(self):
        self.conn = make_db()
        yield
        self.conn.close()

    def test_prunes_old_fine_keeps_coarse_and_recent(self):
        now = int(time.time())
        today = now // 86400
        old = today - config.GRID_FINE_RETENTION_DAYS - 1
        self.conn.executemany(
            "INSERT INTO grid_daily(scale, day, lat_b, lon_b, w) VALUES (?,?,?,?,1)",
            [(100, old, 1, 1), (100, today, 1, 1), (10, old, 1, 1)],
        )
        rollups.prune_fine(self.conn, now)
        rows = {tuple(r) for r in self.conn.execute("SELECT scale, day FROM grid_daily")}
        assert rows == {(100, today), (10, old)}

    def test_prunes_boundary_exactly(self):
        """Row at day == cutoff_day survives (DELETE uses strict <)."""
        now = int(time.time())
        today = now // 86400
        cutoff_day = today - config.GRID_FINE_RETENTION_DAYS
        # cutoff_day itself must survive; cutoff_day - 1 must be deleted
        self.conn.executemany(
            "INSERT INTO grid_daily(scale, day, lat_b, lon_b, w) VALUES (?,?,?,?,1)",
            [(100, cutoff_day, 1, 1), (100, cutoff_day - 1, 1, 2)],
        )
        rollups.prune_fine(self.conn, now)
        days = {r[0] for r in self.conn.execute(
            "SELECT day FROM grid_daily WHERE scale = 100")}
        assert cutoff_day in days
        assert cutoff_day - 1 not in days

    def test_retention_zero_still_keeps_yesterday(self, monkeypatch):
        # Defensive (audit 2026-06-15 Low): even if the config clamp were ever
        # relaxed to 0, the live 24h window (today + yesterday) must survive.
        monkeypatch.setattr(config, "GRID_FINE_RETENTION_DAYS", 0)
        now = int(time.time())
        today = now // 86400
        self.conn.executemany(
            "INSERT INTO grid_daily(scale, day, lat_b, lon_b, w) VALUES (?,?,?,?,1)",
            [(100, today, 1, 1), (100, today - 1, 1, 2)],
        )
        rollups.prune_fine(self.conn, now)
        days = {r[0] for r in self.conn.execute(
            "SELECT day FROM grid_daily WHERE scale = 100")}
        assert today in days
        assert today - 1 in days  # yesterday survives via the max(1, …) floor


RLAT, RLON = 52.0, 21.0


def _seed_flight(conn) -> int:
    conn.execute(
        "INSERT INTO flights (icao_hex, first_seen, last_seen) VALUES ('abc123', 0, 0)")
    return conn.execute("SELECT id FROM flights").fetchone()[0]


def _seed_day(conn, fid, day, pts):
    """pts: iterable of (offset_s, lat, lon); one position row each."""
    for off, lat, lon in pts:
        insert_position(conn, fid, day * 86400 + off, lat=lat, lon=lon)
    conn.commit()


def _rollup_state(conn, day):
    grid = {(r[0], r[1], r[2]): r[3] for r in conn.execute(
        "SELECT scale, lat_b, lon_b, w FROM grid_daily WHERE day = ?", (day,))}
    cov = {r[0]: r[1] for r in conn.execute(
        "SELECT bearing_b, max_nm FROM coverage_daily WHERE day = ?", (day,))}
    return grid, cov


class TestRebuildDay:
    DAY = 20000

    @pytest.fixture(autouse=True)
    def setup(self):
        self.conn = make_db()
        self.fid = _seed_flight(self.conn)
        _seed_day(self.conn, self.fid, self.DAY, [
            (10, 52.20, 21.00), (20, 52.20, 21.00), (30, 52.21, 21.30),
            (40, 51.50, 20.50),
        ])
        yield
        self.conn.close()

    def _inflate(self):
        """What the pre-fix live accumulator left behind: extra fixes + a
        coverage bin/peak that no committed position backs."""
        for scale, lb, lob in ((rollups.COARSE_SCALE, 522, 210),
                               (rollups.FINE_SCALE, 5220, 2100)):
            self.conn.execute(
                "INSERT INTO grid_daily(scale, day, lat_b, lon_b, w) VALUES (?,?,?,?,?) "
                "ON CONFLICT(scale, day, lat_b, lon_b) DO UPDATE SET w = w + excluded.w",
                (scale, self.DAY, lb, lob, 7))
        self.conn.execute(
            "INSERT OR REPLACE INTO coverage_daily(day, bearing_b, max_nm) VALUES (?,?,?)",
            (self.DAY, 200, 250.0))
        self.conn.commit()

    def test_replace_false_on_empty_equals_day_stats(self):
        with self.conn:
            rollups.rebuild_day(self.conn, self.DAY, RLAT, RLON, replace=False)
        st = rollups.day_stats(self.conn, self.DAY, RLAT, RLON)
        grid, cov = _rollup_state(self.conn, self.DAY)
        assert sum(w for (s, _, _), w in grid.items() if s == rollups.COARSE_SCALE) == 4
        assert st["coarse_sum"] == 4 and st["fine_sum"] == 4
        assert sum(w for (s, _, _), w in grid.items() if s == rollups.FINE_SCALE) == 4
        assert cov == pytest.approx(st["coverage"])
        assert grid[(rollups.FINE_SCALE, 5220, 2100)] == 2

    def test_replace_false_merges_into_existing(self):
        """Backfill behaviour: upsert adds, never deletes."""
        self._inflate()
        with self.conn:
            rollups.rebuild_day(self.conn, self.DAY, RLAT, RLON, replace=False)
        grid, cov = _rollup_state(self.conn, self.DAY)
        assert grid[(rollups.COARSE_SCALE, 522, 210)] == 7 + 2
        assert cov[200] == 250.0   # MAX() keeps the stale peak

    def test_replace_true_makes_rollups_equal_positions(self):
        self._inflate()
        with self.conn:
            rollups.rebuild_day(self.conn, self.DAY, RLAT, RLON, replace=True)
        st = rollups.day_stats(self.conn, self.DAY, RLAT, RLON)
        grid, cov = _rollup_state(self.conn, self.DAY)
        for scale, key in ((rollups.COARSE_SCALE, "coarse_sum"),
                           (rollups.FINE_SCALE, "fine_sum")):
            assert sum(w for (s, _, _), w in grid.items() if s == scale) == st[key] == 4
        assert 200 not in cov
        assert cov == pytest.approx(st["coverage"])

    def test_replace_true_fine_false_leaves_fine_rows(self):
        self._inflate()
        fine_before = {k: v for k, v in _rollup_state(self.conn, self.DAY)[0].items()
                       if k[0] == rollups.FINE_SCALE}
        with self.conn:
            rollups.rebuild_day(self.conn, self.DAY, RLAT, RLON,
                                replace=True, fine=False)
        grid, _ = _rollup_state(self.conn, self.DAY)
        assert {k: v for k, v in grid.items() if k[0] == rollups.FINE_SCALE} == fine_before
        assert sum(w for (s, _, _), w in grid.items() if s == rollups.COARSE_SCALE) == 4

    def test_replace_does_not_touch_other_days(self):
        self.conn.execute(
            "INSERT INTO grid_daily(scale, day, lat_b, lon_b, w) VALUES (10, ?, 1, 1, 9)",
            (self.DAY + 1,))
        self.conn.execute(
            "INSERT INTO coverage_daily(day, bearing_b, max_nm) VALUES (?, 5, 1.5)",
            (self.DAY + 1,))
        self.conn.commit()
        with self.conn:
            rollups.rebuild_day(self.conn, self.DAY, RLAT, RLON, replace=True)
        grid, cov = _rollup_state(self.conn, self.DAY + 1)
        assert grid == {(10, 1, 1): 9} and cov == {5: 1.5}

    def test_day_stats_ignores_null_coords_and_other_days(self):
        insert_position(self.conn, self.fid, self.DAY * 86400 + 50, source_type="mlat")
        _seed_day(self.conn, self.fid, self.DAY + 1, [(5, 52.0, 21.5)])
        st = rollups.day_stats(self.conn, self.DAY, RLAT, RLON)
        assert st["coarse_sum"] == 4 and st["fine_sum"] == 4

    def test_day_stats_empty_day(self):
        assert rollups.day_stats(self.conn, self.DAY + 5, RLAT, RLON) == {
            "coarse_sum": 0, "fine_sum": 0, "coverage": {}}
