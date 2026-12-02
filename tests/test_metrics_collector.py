"""
Tests for metrics_collector.py — receiver stats time-series collector.
Also includes API endpoint tests via FastAPI TestClient.
"""

import importlib
import json
import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

from readsbstats import config, database, enrichment, web
from readsbstats import cache
from readsbstats.api import _deps


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

from tests._helpers import make_db  # noqa: E402 — kept under section header


# Full sample mirroring the user's real stats.json structure
SAMPLE_STATS = {
    "now": 1777022965.0,
    "gain_db": 43.9,
    "estimated_ppm": 1.3,
    "aircraft_with_pos": 15,
    "aircraft_without_pos": 2,
    "aircraft_count_by_type": {
        "adsb_icao": 14, "adsb_icao_nt": 0, "adsr_icao": 0,
        "tisb_icao": 0, "adsc": 0, "mlat": 2, "other": 0,
        "mode_s": 1, "adsb_other": 0, "adsr_other": 0,
        "tisb_trackfile": 0, "tisb_other": 0, "mode_ac": 0, "unknown": 0,
    },
    "last1min": {
        "start": 1777022905.0,
        "end": 1777022965.0,
        "local": {
            "samples_processed": 143982592,
            "samples_dropped": 0,
            "samples_lost": 0,
            "modeac": 0,
            "modes": 1338971,
            "bad": 923610,
            "unknown_icao": 409632,
            "accepted": [5391, 338],
            "signal": -15.4,
            "noise": -35.5,
            "peak_signal": -2.9,
            "strong_signals": 2,
        },
        "messages": 5960,
        "position_count_total": 650,
        "position_count_by_type": {
            "adsb_icao": 606, "mlat": 44, "other": 0, "mode_s": 0,
        },
        "remote": {
            "modeac": 0, "modes": 231, "basestation": 0,
            "bad": 0, "unknown_icao": 0, "accepted": [231, 0],
            "bytes_in": 5318, "bytes_out": 788088,
        },
        "cpr": {
            "surface": 0, "airborne": 615,
            "global_ok": 599, "global_bad": 0, "global_range": 0,
            "global_speed": 0, "global_skipped": 0,
            "local_ok": 7, "local_aircraft_relative": 7,
            "local_receiver_relative": 0, "local_skipped": 9,
            "local_range": 0, "local_speed": 0, "filtered": 0,
        },
        "altitude_suppressed": 0,
        "cpu": {
            "demod": 4602, "reader": 1676, "background": 1580,
            "aircraft_json": 48, "globe_json": 0, "binCraft": 0,
            "trace_json": 0, "heatmap_and_state": 64,
            "api_workers": 0, "api_update": 38, "remove_stale": 37,
        },
        "tracks": {"all": 0, "single_message": 2},
        "max_distance": 186770,
    },
}


# ---------------------------------------------------------------------------
# _parse_stats
# ---------------------------------------------------------------------------

class TestParseStats:
    @pytest.fixture(autouse=True)
    def setup(self):
        from readsbstats import metrics_collector
        importlib.reload(metrics_collector)
        self.mc = metrics_collector
        yield

    def test_full_stats_data(self):
        ts, row = self.mc._parse_stats(SAMPLE_STATS)
        assert ts == 1777022965
        # Spot-check key fields
        assert row["ac_with_pos"] == 15
        assert row["ac_without_pos"] == 2
        assert row["ac_adsb"] == 14
        assert row["ac_mlat"] == 2
        assert row["signal"] == -15.4
        assert row["noise"] == -35.5
        assert row["peak_signal"] == -2.9
        assert row["strong_signals"] == 2
        assert row["local_modes"] == 1338971
        assert row["local_bad"] == 923610
        assert row["local_unknown_icao"] == 409632
        assert row["local_accepted_0"] == 5391
        assert row["local_accepted_1"] == 338
        assert row["samples_dropped"] == 0
        assert row["samples_lost"] == 0
        assert row["messages"] == 5960
        assert row["positions_total"] == 650
        assert row["positions_adsb"] == 606
        assert row["positions_mlat"] == 44
        assert row["max_distance_m"] == 186770
        assert row["tracks_new"] == 0
        assert row["tracks_single"] == 2
        assert row["cpu_demod"] == 4602
        assert row["cpu_reader"] == 1676
        assert row["cpu_background"] == 1580
        assert row["cpu_aircraft_json"] == 48
        assert row["cpu_heatmap"] == 64
        assert row["remote_modes"] == 231
        assert row["remote_bad"] == 0
        assert row["remote_accepted"] == 231
        assert row["remote_bytes_in"] == 5318
        assert row["remote_bytes_out"] == 788088
        assert row["cpr_airborne"] == 615
        assert row["cpr_global_ok"] == 599
        assert row["cpr_global_bad"] == 0
        assert row["cpr_global_range"] == 0
        assert row["cpr_global_speed"] == 0
        assert row["cpr_global_skipped"] == 0
        assert row["cpr_local_ok"] == 7
        assert row["cpr_local_range"] == 0
        assert row["cpr_local_speed"] == 0
        assert row["cpr_filtered"] == 0
        assert row["altitude_suppressed"] == 0

    def test_all_43_columns_present(self):
        ts, row = self.mc._parse_stats(SAMPLE_STATS)
        assert ts is not None
        for col in self.mc._COLS:
            assert col in row, f"missing column: {col}"

    def test_missing_last1min_returns_none(self):
        ts, row = self.mc._parse_stats({"now": 1.0})
        assert ts is None
        assert row is None

    def test_last1min_not_a_dict_returns_none(self):
        ts, row = self.mc._parse_stats({"last1min": "garbage"})
        assert ts is None
        assert row is None

    def test_missing_end_returns_none(self):
        ts, row = self.mc._parse_stats({"last1min": {"start": 1.0}})
        assert ts is None
        assert row is None

    def test_garbage_end_returns_none(self):
        # Audit-13 A13-026: int(ts) on a non-numeric value used to raise
        # ValueError and abort the whole metrics collection cycle. Now
        # returns (None, None) so the collector logs and continues.
        ts, row = self.mc._parse_stats({"last1min": {"end": "not-a-number"}})
        assert ts is None
        assert row is None

    def test_list_end_returns_none(self):
        # TypeError variant — readsb schema drift could surface a nested
        # structure where a scalar is expected.
        ts, row = self.mc._parse_stats({"last1min": {"end": [42]}})
        assert ts is None
        assert row is None

    def test_missing_local_section(self):
        data = {"last1min": {"end": 100.0, "messages": 42}}
        ts, row = self.mc._parse_stats(data)
        assert ts == 100
        assert row["signal"] is None
        assert row["noise"] is None
        assert row["local_modes"] is None
        assert row["messages"] == 42

    def test_missing_remote_section(self):
        data = {"last1min": {"end": 100.0}}
        ts, row = self.mc._parse_stats(data)
        assert row["remote_modes"] is None
        assert row["remote_bytes_in"] is None

    def test_missing_cpu_section(self):
        data = {"last1min": {"end": 100.0}}
        ts, row = self.mc._parse_stats(data)
        assert row["cpu_demod"] is None
        assert row["cpu_reader"] is None

    def test_missing_cpr_section(self):
        data = {"last1min": {"end": 100.0}}
        ts, row = self.mc._parse_stats(data)
        assert row["cpr_global_ok"] is None
        assert row["cpr_airborne"] is None

    def test_accepted_short_array(self):
        data = {
            "last1min": {
                "end": 100.0,
                "local": {"accepted": [42]},
            }
        }
        ts, row = self.mc._parse_stats(data)
        assert row["local_accepted_0"] == 42
        assert row["local_accepted_1"] is None

    def test_accepted_empty_array(self):
        data = {
            "last1min": {
                "end": 100.0,
                "local": {"accepted": []},
            }
        }
        ts, row = self.mc._parse_stats(data)
        assert row["local_accepted_0"] is None
        assert row["local_accepted_1"] is None

    def test_top_level_aircraft_counts(self):
        data = {
            "aircraft_with_pos": 20,
            "aircraft_without_pos": 5,
            "aircraft_count_by_type": {"adsb_icao": 18, "mlat": 3},
            "last1min": {"end": 100.0},
        }
        ts, row = self.mc._parse_stats(data)
        assert row["ac_with_pos"] == 20
        assert row["ac_without_pos"] == 5
        assert row["ac_adsb"] == 18
        assert row["ac_mlat"] == 3

    def test_missing_aircraft_count_by_type(self):
        data = {
            "aircraft_with_pos": 10,
            "last1min": {"end": 100.0},
        }
        ts, row = self.mc._parse_stats(data)
        assert row["ac_with_pos"] == 10
        assert row["ac_adsb"] is None
        assert row["ac_mlat"] is None

    # PY-4 (Audit 2026-05-31): malformed scalar values (dict/list/non-finite
    # float/bool/oversized int) used to make SQLite binding fail and drop the
    # whole sample. Now each bad leaf becomes None while the rest of the row
    # is preserved.

    def test_malformed_scalar_values_become_none(self):
        """A dict, list, non-finite float, bool, or oversized int in any
        metric field becomes None — the row stays insertable and the other
        fields keep their values."""
        data = {
            "aircraft_with_pos": {"nested": 1},     # dict — drift
            "aircraft_without_pos": [1, 2, 3],      # list — drift
            "last1min": {
                "end": 100.0,
                "local": {
                    "signal": float("inf"),         # non-finite
                    "noise": float("nan"),
                    "modes": True,                  # bool, not an int
                    "bad": 2**64,                   # > SQLite signed 64-bit
                    "accepted": [50, 12],           # valid 2-element array
                },
                "messages": 5000,                   # valid baseline
            },
        }
        ts, row = self.mc._parse_stats(data)
        assert ts == 100
        # Malformed leaves → None
        assert row["ac_with_pos"] is None
        assert row["ac_without_pos"] is None
        assert row["signal"] is None
        assert row["noise"] is None
        assert row["local_modes"] is None
        assert row["local_bad"] is None
        # Valid neighbours preserved
        assert row["messages"] == 5000
        assert row["local_accepted_0"] == 50
        assert row["local_accepted_1"] == 12

    def test_malformed_row_is_insertable(self):
        """End-to-end: a row containing several malformed fields can be
        bound to SQLite without raising. Before PY-4, sqlite3 would have
        raised ProgrammingError on the first dict/list binding and dropped
        the whole sample."""
        data = {
            "aircraft_with_pos": {"x": 1},
            "last1min": {
                "end": 200.0,
                "local": {"signal": float("inf")},
                "messages": 1234,
            },
        }
        ts, row = self.mc._parse_stats(data)
        conn = make_db()
        try:
            # Must not raise.
            self.mc._insert_row(conn, ts, row)
            stored = conn.execute(
                "SELECT messages, signal, ac_with_pos FROM receiver_stats WHERE ts = ?",
                (ts,),
            ).fetchone()
            assert stored["messages"] == 1234
            assert stored["signal"] is None
            assert stored["ac_with_pos"] is None
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# _insert_row
# ---------------------------------------------------------------------------

class TestInsertRow:
    @pytest.fixture(autouse=True)
    def setup(self):
        from readsbstats import metrics_collector
        importlib.reload(metrics_collector)
        self.mc = metrics_collector
        self.conn = make_db()
        yield
        self.conn.close()

    def test_stores_all_columns(self):
        _, row = self.mc._parse_stats(SAMPLE_STATS)
        self.mc._insert_row(self.conn, 1777022965, row)
        r = self.conn.execute(
            "SELECT * FROM receiver_stats WHERE ts = 1777022965"
        ).fetchone()
        assert r is not None
        assert r["signal"] == -15.4
        assert r["ac_with_pos"] == 15
        assert r["messages"] == 5960
        assert r["cpu_demod"] == 4602

    def test_duplicate_ts_ignored(self):
        _, row = self.mc._parse_stats(SAMPLE_STATS)
        self.mc._insert_row(self.conn, 1000, row)
        # Second insert with same ts — no error, row unchanged
        row2 = dict(row)
        row2["signal"] = -99.0
        self.mc._insert_row(self.conn, 1000, row2)
        r = self.conn.execute(
            "SELECT signal FROM receiver_stats WHERE ts = 1000"
        ).fetchone()
        assert r["signal"] == -15.4  # original value kept

    def test_null_values_stored(self):
        row = {c: None for c in self.mc._COLS}
        self.mc._insert_row(self.conn, 2000, row)
        r = self.conn.execute(
            "SELECT * FROM receiver_stats WHERE ts = 2000"
        ).fetchone()
        assert r is not None
        assert r["signal"] is None
        assert r["messages"] is None


# ---------------------------------------------------------------------------
# _poll_stats
# ---------------------------------------------------------------------------

class TestPollStats:
    @pytest.fixture(autouse=True)
    def setup(self, tmp_path):
        from readsbstats import metrics_collector
        importlib.reload(metrics_collector)
        self.mc = metrics_collector
        self.conn = make_db()
        self.tmp = tmp_path
        yield
        self.conn.close()

    def test_successful_poll(self):
        path = self.tmp / "stats.json"
        path.write_text(json.dumps(SAMPLE_STATS))
        result = self.mc._poll_stats(self.conn, str(path))
        assert result is True
        row = self.conn.execute(
            "SELECT * FROM receiver_stats WHERE ts = 1777022965"
        ).fetchone()
        assert row is not None
        assert row["signal"] == -15.4

    def test_missing_file_raises_transient(self):
        with pytest.raises(self.mc._TransientError):
            self.mc._poll_stats(self.conn, str(self.tmp / "nonexistent.json"))

    def test_corrupt_json_raises_transient(self):
        path = self.tmp / "bad.json"
        path.write_text("{invalid json")
        with pytest.raises(self.mc._TransientError):
            self.mc._poll_stats(self.conn, str(path))

    def test_missing_last1min_returns_false(self):
        path = self.tmp / "stats.json"
        path.write_text(json.dumps({"now": 1.0}))
        result = self.mc._poll_stats(self.conn, str(path))
        assert result is False

    def test_duplicate_ts_is_idempotent(self):
        path = self.tmp / "stats.json"
        path.write_text(json.dumps(SAMPLE_STATS))
        self.mc._poll_stats(self.conn, str(path))
        self.mc._poll_stats(self.conn, str(path))
        count = self.conn.execute(
            "SELECT COUNT(*) FROM receiver_stats"
        ).fetchone()[0]
        assert count == 1

    def test_duplicate_ts_returns_false(self):
        # A silently-ignored duplicate (INSERT OR IGNORE on the ts PK) must
        # report False so the loop doesn't log "row inserted" for a no-op —
        # which would mask a stalled last1min.end (stuck feed).
        path = self.tmp / "stats.json"
        path.write_text(json.dumps(SAMPLE_STATS))
        assert self.mc._poll_stats(self.conn, str(path)) is True   # fresh insert
        assert self.mc._poll_stats(self.conn, str(path)) is False  # duplicate ts ignored


# ---------------------------------------------------------------------------
# start_metrics_collector
# ---------------------------------------------------------------------------

class TestRunMetricsLoop:
    """Audit-12 #142 + #148: the loop must (a) reconnect on
    sqlite3.OperationalError so a stale DB handle doesn't wedge the
    collector silently, and (b) back off on any persistent failure
    (not just _TransientError) so a wedged DB doesn't spin the log."""

    @pytest.fixture(autouse=True)
    def setup(self, monkeypatch, tmp_path):
        from readsbstats import metrics_collector
        importlib.reload(metrics_collector)
        self.mc = metrics_collector
        self.monkeypatch = monkeypatch
        self.db_path = str(tmp_path / "metrics.db")
        # Build a real DB so database.connect succeeds on reconnect
        database.init_db(self.db_path)

        monkeypatch.setattr(config, "METRICS_ENABLED", True)
        monkeypatch.setattr(config, "METRICS_INTERVAL", 1)

        # Capture sleep durations and terminate the loop after N iterations.
        self.sleeps: list[float] = []
        self.max_iterations = 5

        def fake_sleep(s):
            self.sleeps.append(s)
            if len(self.sleeps) >= self.max_iterations:
                raise SystemExit  # bail out of the infinite loop

        monkeypatch.setattr(self.mc.time, "sleep", fake_sleep)
        yield

    def _run_until_done(self):
        try:
            self.mc.run_metrics_loop(self.db_path)
        except SystemExit:
            pass

    def test_reconnects_on_operational_error(self):
        """A sqlite3.OperationalError on poll must close the bad conn,
        reopen via database.connect, and recover on the next iteration."""
        call_count = {"n": 0}
        seen_conns: list[int] = []

        def fake_poll(conn, path):
            call_count["n"] += 1
            seen_conns.append(id(conn))
            if call_count["n"] == 1:
                raise sqlite3.OperationalError("database is locked")
            return True

        self.monkeypatch.setattr(self.mc, "_poll_stats", fake_poll)
        connect_count = {"n": 0}
        real_connect = database.connect

        def counting_connect(path):
            connect_count["n"] += 1
            return real_connect(path)

        self.monkeypatch.setattr(self.mc.database, "connect", counting_connect)

        self._run_until_done()

        # Original conn + at least one reconnect after OperationalError
        assert connect_count["n"] >= 2, "did not reconnect on OperationalError"
        # The conn after reconnect must differ from the original
        assert len(set(seen_conns)) >= 2, "loop reused the dead connection"

    def test_backoff_on_persistent_non_transient_error(self):
        """Repeated generic Exception (e.g. DB wedged) must back off, not
        reset to interval every iteration. Previously only _TransientError
        triggered backoff."""
        def fake_poll(conn, path):
            raise RuntimeError("DB wedged")

        self.monkeypatch.setattr(self.mc, "_poll_stats", fake_poll)
        # Avoid spamming reconnects in this test — Exception is not
        # OperationalError, so reconnect shouldn't fire.
        connect_count = {"n": 0}
        real_connect = database.connect

        def counting_connect(path):
            connect_count["n"] += 1
            return real_connect(path)

        self.monkeypatch.setattr(self.mc.database, "connect", counting_connect)

        self._run_until_done()

        # First sleep is METRICS_INTERVAL (1s), subsequent should grow (backoff)
        assert len(self.sleeps) >= 3
        assert self.sleeps[-1] > self.sleeps[0], (
            f"no backoff applied: sleeps={self.sleeps}"
        )
        # Only the initial connection, no reconnect for a non-Operational error
        assert connect_count["n"] == 1

    def test_connect_failure_backs_off_exponentially_capped(self):
        """A failing (re)connect doubles the sleep each cycle up to the 300 s
        cap, instead of retrying at METRICS_INTERVAL and flooding the log."""
        self.monkeypatch.setattr(config, "METRICS_INTERVAL", 60)
        self.max_iterations = 4

        def failing_connect(path):
            raise sqlite3.OperationalError("unable to open database file")

        self.monkeypatch.setattr(self.mc.database, "connect", failing_connect)
        self.monkeypatch.setattr(
            self.mc, "_poll_stats",
            lambda *a: pytest.fail("poll must not run without a connection"))
        self._run_until_done()
        assert self.sleeps == [120, 240, 300, 300]

    def test_disabled_returns_immediately(self, caplog):
        self.monkeypatch.setattr(config, "METRICS_ENABLED", False)
        with caplog.at_level("INFO"):
            self.mc.run_metrics_loop(self.db_path)   # plain return, no loop
        assert self.sleeps == []
        assert any("disabled" in r.getMessage().lower() for r in caplog.records)

    def test_transient_error_backs_off(self):
        """_TransientError (stats file unreadable) doubles the sleep instead
        of hammering the missing file at full cadence."""
        def fake_poll(conn, path):
            raise self.mc._TransientError("stats file unreadable")

        self.monkeypatch.setattr(self.mc, "_poll_stats", fake_poll)
        self._run_until_done()
        assert len(self.sleeps) >= 3
        assert self.sleeps[1] > self.sleeps[0], (
            f"transient error did not back off: sleeps={self.sleeps}"
        )

    def test_reconnect_failure_logged_and_loop_survives(self, caplog):
        """OperationalError handler: a conn whose close() raises must be
        tolerated, and a failing reconnect must be logged and retried next
        cycle — never crash the thread."""
        def fake_poll(conn, path):
            raise sqlite3.OperationalError("disk I/O error")

        self.monkeypatch.setattr(self.mc, "_poll_stats", fake_poll)

        class BoomCloseConn:
            def close(self):
                raise RuntimeError("close failed")

        connects = {"n": 0}

        def flaky_connect(path):
            connects["n"] += 1
            if connects["n"] == 1:
                return BoomCloseConn()        # initial conn: close() raises
            raise RuntimeError("disk gone")   # every reconnect fails

        self.monkeypatch.setattr(self.mc.database, "connect", flaky_connect)
        with caplog.at_level("ERROR"):
            self._run_until_done()
        # initial connect + a retry on every later cycle (not just one attempt)
        assert connects["n"] >= 3
        assert any("Metrics reconnect failed" in r.getMessage()
                   for r in caplog.records)

    def test_recovers_after_failed_reconnect_with_real_closed_conn(self):
        """A failed reconnect must not leave the loop holding the closed
        handle forever: the next cycle reconnects and polls on a live conn."""
        real_connect = database.connect
        connects = {"n": 0}

        def flaky_connect(path):
            connects["n"] += 1
            if connects["n"] == 2:                 # first reconnect fails
                raise RuntimeError("disk gone")
            return real_connect(path)

        polls = {"n": 0, "ok": 0}

        def fake_poll(conn, path):
            polls["n"] += 1
            if polls["n"] == 1:
                raise sqlite3.OperationalError("disk I/O error")
            conn.execute("SELECT 1")               # ProgrammingError on a closed conn
            polls["ok"] += 1
            return True

        self.monkeypatch.setattr(self.mc.database, "connect", flaky_connect)
        self.monkeypatch.setattr(self.mc, "_poll_stats", fake_poll)
        self._run_until_done()
        assert polls["ok"] >= 1, "loop kept using the closed connection"
        assert connects["n"] >= 3

    def test_rows_inserted_after_failed_reconnect(self, tmp_path):
        """End to end with the real poll: rows land after a failed reconnect."""
        stats = tmp_path / "stats.json"
        stats.write_text(json.dumps(SAMPLE_STATS))
        self.monkeypatch.setattr(config, "STATS_JSON", str(stats))
        real_connect = database.connect
        real_poll = self.mc._poll_stats
        connects = {"n": 0}
        polls = {"n": 0}

        def flaky_connect(path):
            connects["n"] += 1
            if connects["n"] == 2:
                raise RuntimeError("disk gone")
            return real_connect(path)

        def poll(conn, path):
            polls["n"] += 1
            if polls["n"] == 1:
                raise sqlite3.OperationalError("disk I/O error")
            return real_poll(conn, path)

        self.monkeypatch.setattr(self.mc.database, "connect", flaky_connect)
        self.monkeypatch.setattr(self.mc, "_poll_stats", poll)
        self._run_until_done()
        c = real_connect(self.db_path)
        try:
            n = c.execute("SELECT COUNT(*) FROM receiver_stats").fetchone()[0]
        finally:
            c.close()
        assert n >= 1

    def test_failing_initial_connect_does_not_kill_loop(self, caplog):
        """database.connect raising at thread start must be logged and retried,
        not propagate and end the metrics thread."""
        real_connect = database.connect
        connects = {"n": 0}
        polled = {"n": 0}

        def flaky_connect(path):
            connects["n"] += 1
            if connects["n"] == 1:
                raise sqlite3.OperationalError("unable to open database file")
            return real_connect(path)

        def fake_poll(conn, path):
            conn.execute("SELECT 1")
            polled["n"] += 1
            return True

        self.monkeypatch.setattr(self.mc.database, "connect", flaky_connect)
        self.monkeypatch.setattr(self.mc, "_poll_stats", fake_poll)
        with caplog.at_level("ERROR"):
            self._run_until_done()
        assert connects["n"] >= 2
        assert polled["n"] >= 1
        assert self.sleeps, "loop never reached its sleep"


class TestStartMetricsCollector:
    @pytest.fixture(autouse=True)
    def setup(self, monkeypatch):
        from readsbstats import metrics_collector
        importlib.reload(metrics_collector)
        self.mc = metrics_collector
        self.monkeypatch = monkeypatch
        yield

    def test_disabled_returns_none(self):
        self.monkeypatch.setattr(config, "METRICS_ENABLED", False)
        result = self.mc.start_metrics_collector()
        assert result is None

    def test_enabled_starts_thread(self):
        self.monkeypatch.setattr(config, "METRICS_ENABLED", True)
        # Mock the loop to exit immediately
        self.monkeypatch.setattr(self.mc, "run_metrics_loop", lambda db_path: None)
        t = self.mc.start_metrics_collector()
        assert t is not None
        assert t.daemon is True
        assert t.name == "metrics-collector"
        t.join(timeout=2)

    def test_idempotent_returns_same_thread(self):
        import threading
        stop = threading.Event()
        self.monkeypatch.setattr(config, "METRICS_ENABLED", True)
        self.monkeypatch.setattr(self.mc, "run_metrics_loop", lambda db_path: stop.wait())
        t1 = self.mc.start_metrics_collector()
        t2 = self.mc.start_metrics_collector()
        assert t1 is t2
        stop.set()
        t1.join(timeout=2)


# ---------------------------------------------------------------------------
# API — /api/metrics
# ---------------------------------------------------------------------------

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


def _insert_metric_row(conn, ts, signal=-15.0, noise=-35.0, messages=5000,
                       max_distance_m=200000, ac_with_pos=10, **kwargs):
    """Insert a minimal metrics row for testing."""
    from readsbstats.metrics_collector import _COLS, _INSERT_SQL
    row = {c: None for c in _COLS}
    row.update(signal=signal, noise=noise, messages=messages,
               max_distance_m=max_distance_m, ac_with_pos=ac_with_pos)
    row.update(kwargs)
    values = tuple(row.get(c) for c in _COLS)
    conn.execute(_INSERT_SQL, (ts, *values))
    conn.commit()


# The Jinja /metrics page was deleted at v2.0.0 cutover; the React SPA at
# /metrics owns the UI. /api/metrics endpoint tests live in TestMetricsApi
# below; the "no data" hint is now rendered client-side from the empty
# /api/metrics response, so server-side rendering tests no longer apply.


class TestMetricsApi:
    def test_empty_table(self, client):
        resp = client.get("/api/metrics?metrics=signal,noise")
        assert resp.status_code == 200
        data = resp.json()
        assert data["metrics"] == ["signal", "noise"]
        assert data["data"] == [[], [], []]

    def test_returns_data(self, client, db_conn):
        now = int(time.time())
        _insert_metric_row(db_conn, now - 60, signal=-12.0, noise=-33.0)
        _insert_metric_row(db_conn, now, signal=-15.0, noise=-35.0)
        resp = client.get(f"/api/metrics?from={now - 120}&to={now + 1}&metrics=signal,noise")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["data"]) == 3  # [timestamps, signal, noise]
        assert len(data["data"][0]) == 2
        assert data["data"][1][0] == -12.0
        assert data["data"][2][1] == -35.0

    def test_invalid_column_400(self, client):
        resp = client.get("/api/metrics?metrics=signal,evil_sql")
        assert resp.status_code == 400
        assert "evil_sql" in resp.json()["error"]

    def test_empty_metrics_returns_empty(self, client):
        resp = client.get("/api/metrics?metrics=")
        assert resp.status_code == 200
        data = resp.json()
        assert data["metrics"] == []
        assert data["data"] == []

    def test_default_time_range(self, client, db_conn):
        """Without from/to params, defaults to last 24h."""
        now = int(time.time())
        _insert_metric_row(db_conn, now - 3600, signal=-10.0)    # 1h ago — in range
        _insert_metric_row(db_conn, now - 100000, signal=-20.0)  # ~28h ago — out of range
        resp = client.get("/api/metrics?metrics=signal")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["data"][0]) == 1
        assert data["data"][1][0] == -10.0

    def test_bucket_seconds_raw_for_short_range(self, client, db_conn):
        """Range <= 24h should return raw data (bucket_seconds=0)."""
        now = int(time.time())
        _insert_metric_row(db_conn, now, signal=-15.0)
        resp = client.get(f"/api/metrics?from={now - 3600}&to={now + 1}&metrics=signal")
        data = resp.json()
        assert data["bucket_seconds"] == 0

    def test_bucket_seconds_5min_for_7d(self, client, db_conn):
        """Range within 7 days should use 5-min buckets."""
        now = int(time.time())
        _insert_metric_row(db_conn, now, signal=-15.0)
        resp = client.get(f"/api/metrics?from={now - 604000}&to={now + 1}&metrics=signal")
        data = resp.json()
        assert data["bucket_seconds"] == 300

    def test_bucket_seconds_15min_for_30d(self, client, db_conn):
        """Range between 7 and 30 days uses 15-min buckets."""
        now = int(time.time())
        _insert_metric_row(db_conn, now, signal=-15.0)
        resp = client.get(f"/api/metrics?from={now - 20 * 86400}&to={now + 1}&metrics=signal")
        assert resp.json()["bucket_seconds"] == 900

    def test_bucket_seconds_1h_for_range_over_30d(self, client, db_conn):
        """Range between 30 and 90 days uses 1-hour buckets, grouped on hour
        boundaries, with SUM semantics for counters."""
        base = 1_000_000                      # 277.77 h -> bucket ts 997_200
        _insert_metric_row(db_conn, base, messages=100)
        _insert_metric_row(db_conn, base + 60, messages=200)       # same hour
        _insert_metric_row(db_conn, base + 7200, messages=5)       # two hours later
        resp = client.get(
            f"/api/metrics?from={base - 1}&to={base + 60 * 86400}&metrics=messages")
        data = resp.json()
        assert data["bucket_seconds"] == 3600
        assert data["data"][0] == [997_200, 1_004_400]
        assert data["data"][1] == [300, 5]

    def test_bucket_seconds_4h_for_range_over_90d(self, client, db_conn):
        """Range beyond 90 days uses 4-hour buckets."""
        base = 1_000_000                      # 69.4 x 4h -> bucket ts 993_600
        _insert_metric_row(db_conn, base, messages=100)
        _insert_metric_row(db_conn, base + 3000, messages=200)     # same 4 h bucket
        _insert_metric_row(db_conn, base + 20000, messages=7)      # a later bucket
        resp = client.get(
            f"/api/metrics?from={base - 1}&to={base + 120 * 86400}&metrics=messages")
        data = resp.json()
        assert data["bucket_seconds"] == 14400
        assert data["data"][0] == [993_600, 1_008_000]
        assert data["data"][1] == [300, 7]

    def test_aggregation_sum_for_messages(self, client, db_conn):
        """Messages are SUM-aggregated in buckets."""
        base = 1_000_000
        _insert_metric_row(db_conn, base, messages=100)
        _insert_metric_row(db_conn, base + 60, messages=200)
        # Range within 7 days to trigger 5-min bucketing
        resp = client.get(f"/api/metrics?from={base - 1}&to={base + 86400}&metrics=messages")
        data = resp.json()
        assert data["bucket_seconds"] == 300
        # Both rows fall in the same 5-min bucket → SUM = 300
        assert data["data"][1][0] == 300

    def test_aggregation_avg_for_signal(self, client, db_conn):
        """Signal is AVG-aggregated in buckets."""
        base = 1_000_000
        _insert_metric_row(db_conn, base, signal=-10.0)
        _insert_metric_row(db_conn, base + 60, signal=-20.0)
        resp = client.get(f"/api/metrics?from={base - 1}&to={base + 604800}&metrics=signal")
        data = resp.json()
        # Both in same bucket → AVG = -15.0
        assert data["data"][1][0] == pytest.approx(-15.0)

    def test_aggregation_max_for_distance(self, client, db_conn):
        """max_distance_m is MAX-aggregated in buckets."""
        base = 1_000_000
        _insert_metric_row(db_conn, base, max_distance_m=100000)
        _insert_metric_row(db_conn, base + 60, max_distance_m=200000)
        resp = client.get(f"/api/metrics?from={base - 1}&to={base + 604800}&metrics=max_distance_m")
        data = resp.json()
        assert data["data"][1][0] == 200000

    def test_response_has_no_enabled_field(self, client):
        """API response doesn't leak collector config to the web layer."""
        resp = client.get("/api/metrics?metrics=signal")
        assert "enabled" not in resp.json()


# ---------------------------------------------------------------------------
# Schema — receiver_stats table exists
# ---------------------------------------------------------------------------

class TestReceiverStatsSchema:
    @pytest.fixture(autouse=True)
    def setup(self):
        self.conn = make_db()
        yield
        self.conn.close()

    def test_table_exists(self):
        tables = {row[0] for row in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        assert "receiver_stats" in tables

    def test_ts_is_primary_key(self):
        cols = self.conn.execute("PRAGMA table_info(receiver_stats)").fetchall()
        ts_col = [c for c in cols if c[1] == "ts"][0]
        assert ts_col[5] == 1  # pk flag

    def test_column_count(self):
        cols = self.conn.execute("PRAGMA table_info(receiver_stats)").fetchall()
        assert len(cols) == 44  # ts + 43 metrics
