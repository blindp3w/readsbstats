"""
Tests for collector.py — pure functions and DB-backed flight logic.
Uses an in-memory SQLite database; no real aircraft.json or network I/O.
"""

import datetime as _real_dt
import json
import os
import signal
import sqlite3
import sys
import tempfile
import threading
import time

import pytest

from readsbstats import config, database, enrichment


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

from tests._helpers import CountingConn, insert_position, make_db  # noqa: E402 — kept under section header


def _reset_collector_state():
    """Clear all module-level globals in collector between tests."""
    from readsbstats import collector
    collector._active.clear()
    collector._notified_icao.clear()
    collector._squawk_notified.clear()
    collector._last_mtime = 0.0
    collector._feed_unreadable.ok()
    collector._feed_stale.ok()
    # rate-limit state of the per-aircraft error log (A2611-01)
    collector._ingest_err_logged.clear()
    collector._skip_summary_logged_at = None
    collector._feed_now_logged_at = None
    collector._watchlist_skip_logged.clear()
    _flush_notification_queue()


def _flush_notification_queue():
    """Drop alerts left on the module-global queue by an earlier test, without
    dispatching them (they would reach whatever notifier patches are active
    now), then wait for the one the consumer may already be dispatching."""
    import queue
    from readsbstats import collector
    while True:
        try:
            collector._notification_queue.get_nowait()
        except queue.Empty:
            break
        collector._notification_queue.task_done()
    collector._drain_notifications(timeout=5.0)


class TestResetCollectorState:
    def test_reset_collector_state_flushes_notification_queue(self):
        """The notification queue is a module global that outlives each test.
        An alert one test enqueued but never drained was dispatched during the
        next test, into that test's patched notifier (flaky
        test_ghost_position_with_emergency_squawk_does_not_notify). The reset
        must leave the queue empty with no unfinished work."""
        from readsbstats import collector
        collector.stop_notification_consumer()
        collector._notification_queue.put_nowait(
            ("sqk", "aa0001", None, None, "7700", 1.0))
        _reset_collector_state()
        assert collector._notification_queue.empty()
        assert collector._notification_queue.unfinished_tasks == 0


# ---------------------------------------------------------------------------
# _sd_notify / _shutdown
# ---------------------------------------------------------------------------

class TestSdNotify:
    def test_noop_without_notify_socket(self, monkeypatch):
        from readsbstats import collector
        monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
        collector._sd_notify("READY=1")  # should not raise

    def test_sends_to_socket(self, monkeypatch):
        from readsbstats import collector
        import socket as _socket
        import shutil
        tmpdir = tempfile.mkdtemp(dir="/tmp")
        sock_path = os.path.join(tmpdir, "n.sock")
        server = _socket.socket(_socket.AF_UNIX, _socket.SOCK_DGRAM)
        try:
            server.bind(sock_path)
            monkeypatch.setenv("NOTIFY_SOCKET", sock_path)
            collector._sd_notify("WATCHDOG=1")
            data = server.recv(256)
            assert data == b"WATCHDOG=1"
        finally:
            server.close()
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_abstract_socket(self, monkeypatch):
        """@ prefix should be converted to null byte for abstract sockets."""
        from readsbstats import collector
        sent = []

        class FakeSock:
            def __init__(self, *a):
                pass

            def sendto(self, data, addr):
                sent.append((data, addr))

            def close(self):
                pass

        monkeypatch.setattr(collector.socket, "socket", FakeSock)
        monkeypatch.setenv("NOTIFY_SOCKET", "@/test/notify")
        collector._sd_notify("READY=1")
        assert sent == [(b"READY=1", "\0/test/notify")]

    @pytest.mark.skipif(not sys.platform.startswith("linux"),
                        reason="abstract AF_UNIX sockets are Linux-only")
    def test_abstract_socket_real_listener(self, monkeypatch):
        """End to end: a datagram sent to '@name' reaches a socket bound to
        the abstract address '\\0name'."""
        from readsbstats import collector
        import socket as _socket
        name = f"rsbs-test-{os.getpid()}-{time.monotonic_ns()}"
        server = _socket.socket(_socket.AF_UNIX, _socket.SOCK_DGRAM)
        try:
            server.bind("\0" + name)
            server.settimeout(2)
            monkeypatch.setenv("NOTIFY_SOCKET", "@" + name)
            collector._sd_notify("READY=1")
            assert server.recv(256) == b"READY=1"
        finally:
            server.close()


class TestShutdown:
    def test_sets_running_false(self, monkeypatch):
        from readsbstats import collector
        monkeypatch.setattr(collector, "_running", True)
        collector._shutdown(signal.SIGTERM, None)
        assert collector._running is False


class TestWatchdogLoop:
    def test_emits_watchdog_then_stops_on_running_false(self, monkeypatch):
        """Watchdog loop must emit at least one WATCHDOG=1 and exit when
        _running goes False, without taking another full sleep cycle."""
        from readsbstats import collector
        import threading as _t
        sent: list[str] = []
        monkeypatch.setattr(collector, "_sd_notify", lambda m: sent.append(m))
        # Compress the interval so the test stays fast.
        monkeypatch.setattr(collector, "_WATCHDOG_INTERVAL_SEC", 1)
        monkeypatch.setattr(collector, "_running", True)
        thread = _t.Thread(target=collector._watchdog_loop, daemon=True)
        thread.start()
        # Wait for first beat.
        for _ in range(20):
            if sent:
                break
            time.sleep(0.05)
        assert sent and sent[0] == "WATCHDOG=1"
        monkeypatch.setattr(collector, "_running", False)
        thread.join(timeout=3)
        assert not thread.is_alive()

    def test_shutdown_mid_sleep_returns_within_one_slice(self, monkeypatch):
        """If _running flips while sleeping, the loop must bail out on the next
        1 s slice (deterministic: the stubbed sleep flips the flag)."""
        from readsbstats import collector
        sent: list[str] = []
        sleeps: list[float] = []
        monkeypatch.setattr(collector, "_sd_notify", lambda m: sent.append(m))
        monkeypatch.setattr(collector, "_WATCHDOG_INTERVAL_SEC", 10)
        monkeypatch.setattr(collector, "_running", True)

        def fake_sleep(secs):
            sleeps.append(secs)
            monkeypatch.setattr(collector, "_running", False)

        monkeypatch.setattr(collector.time, "sleep", fake_sleep)
        collector._watchdog_loop()
        assert sent == ["WATCHDOG=1"]
        assert sleeps == [1]   # 1 of 10 slices, then returned

    def test_does_not_emit_when_running_false_at_entry(self, monkeypatch):
        from readsbstats import collector
        sent: list[str] = []
        monkeypatch.setattr(collector, "_sd_notify", lambda m: sent.append(m))
        monkeypatch.setattr(collector, "_running", False)
        collector._watchdog_loop()
        assert sent == []


class TestSdNotifyNeverRaises:
    """A2612-06: an OSError from the notify socket used to escape _sd_notify,
    killing the watchdog thread (systemd then kills a healthy collector after
    WatchdogSec) or crashing startup at READY=1."""

    @pytest.fixture(autouse=True)
    def setup(self, monkeypatch):
        from readsbstats import collector
        monkeypatch.setattr(collector, "_notify_failing", False, raising=False)
        yield

    def test_missing_socket_path_does_not_raise_and_warns_once(self, monkeypatch, caplog):
        from readsbstats import collector
        monkeypatch.setenv("NOTIFY_SOCKET", "/nonexistent-rsbs-test/notify.sock")
        with caplog.at_level("WARNING", logger="collector"):
            collector._sd_notify("WATCHDOG=1")
            collector._sd_notify("WATCHDOG=1")
        warnings = [r for r in caplog.records if "sd_notify" in r.getMessage()]
        assert len(warnings) == 1

    def test_watchdog_keeps_beating_after_a_failed_send(self, monkeypatch, caplog):
        from readsbstats import collector
        attempts: list[bytes] = []

        class FlakySock:
            def __init__(self, *a):
                pass

            def sendto(self, data, addr):
                attempts.append(data)
                if len(attempts) == 1:
                    raise ConnectionRefusedError("manager reloading")

            def close(self):
                pass

        monkeypatch.setattr(collector.socket, "socket", FlakySock)
        monkeypatch.setenv("NOTIFY_SOCKET", "@/test/notify")
        monkeypatch.setattr(collector, "_WATCHDOG_INTERVAL_SEC", 1)
        monkeypatch.setattr(collector, "_running", True)

        def fake_sleep(_secs):
            if len(attempts) >= 3:
                monkeypatch.setattr(collector, "_running", False)

        monkeypatch.setattr(collector.time, "sleep", fake_sleep)
        with caplog.at_level("INFO", logger="collector"):
            collector._watchdog_loop()   # must return normally, not raise
        assert attempts == [b"WATCHDOG=1"] * 3
        msgs = [r.getMessage() for r in caplog.records]
        assert any("sd_notify" in m and "recovered" in m for m in msgs)


# ---------------------------------------------------------------------------
# _coerce_float / _coerce_int — feed-data numeric coercion
# ---------------------------------------------------------------------------

class TestCoerceHelpers:
    def test_coerce_float_rejects_bool(self):
        # isinstance(True, int) is True in Python — feed data like "gs": true
        # must become None, not 1.0.
        from readsbstats.collector import _coerce_float
        assert _coerce_float(True) is None
        assert _coerce_float(False) is None

    def test_coerce_int_rejects_bool(self):
        from readsbstats.collector import _coerce_int
        assert _coerce_int(True) is None
        assert _coerce_int(False) is None

    def test_coerce_int_passes_int_through(self):
        from readsbstats.collector import _coerce_int
        assert _coerce_int(35000) == 35000

    def test_coerce_int_truncates_finite_float(self):
        from readsbstats.collector import _coerce_int
        assert _coerce_int(7.9) == 7

    def test_coerce_int_rejects_non_finite_float(self):
        from readsbstats.collector import _coerce_int
        assert _coerce_int(float("nan")) is None
        assert _coerce_int(float("inf")) is None


# ---------------------------------------------------------------------------
# Source classification
# ---------------------------------------------------------------------------

class TestIsAdsb:
    @pytest.mark.parametrize("src", ["adsb_icao", "adsb_icao_nt", "adsr_icao", "adsc"])
    def test_true(self, src):
        from readsbstats.collector import _is_adsb
        assert _is_adsb(src) is True

    @pytest.mark.parametrize("src", ["mlat", "mode_s", "other", None, ""])
    def test_false(self, src):
        from readsbstats.collector import _is_adsb
        assert _is_adsb(src) is False


class TestIsMlat:
    def test_mlat_true(self):
        from readsbstats.collector import _is_mlat
        assert _is_mlat("mlat") is True

    @pytest.mark.parametrize("src", ["adsb_icao", "mode_s", None, ""])
    def test_others_false(self, src):
        from readsbstats.collector import _is_mlat
        assert _is_mlat(src) is False


# ---------------------------------------------------------------------------
# _primary_source
# ---------------------------------------------------------------------------

class TestPrimarySource:
    def test_zero_total_returns_other(self):
        from readsbstats.collector import _primary_source
        assert _primary_source(0, 0, 0) == "other"

    def test_100_pct_adsb(self):
        from readsbstats.collector import _primary_source
        assert _primary_source(10, 0, 10) == "adsb"

    def test_exactly_80_pct_adsb(self):
        from readsbstats.collector import _primary_source
        assert _primary_source(8, 0, 10) == "adsb"

    def test_just_below_80_pct_adsb_falls_to_mixed(self):
        from readsbstats.collector import _primary_source
        # 79/100 = 0.79, mlat=0 so adsb+mlat=0.79 >= 0.5 → mixed
        assert _primary_source(79, 0, 100) == "mixed"

    def test_100_pct_mlat(self):
        from readsbstats.collector import _primary_source
        assert _primary_source(0, 10, 10) == "mlat"

    def test_exactly_80_pct_mlat(self):
        from readsbstats.collector import _primary_source
        assert _primary_source(0, 8, 10) == "mlat"

    def test_just_below_80_pct_mlat_falls_to_mixed(self):
        from readsbstats.collector import _primary_source
        assert _primary_source(0, 79, 100) == "mixed"

    def test_mixed_adsb_plus_mlat_above_50_pct(self):
        from readsbstats.collector import _primary_source
        # adsb=3, mlat=3, total=10 → combined=60% → mixed
        assert _primary_source(3, 3, 10) == "mixed"

    def test_exactly_50_pct_combined(self):
        from readsbstats.collector import _primary_source
        # adsb=3, mlat=2, total=10 → combined=50% → mixed
        assert _primary_source(3, 2, 10) == "mixed"

    def test_below_50_pct_combined_returns_other(self):
        from readsbstats.collector import _primary_source
        # adsb=2, mlat=2, total=10 → combined=40% → other
        assert _primary_source(2, 2, 10) == "other"

    def test_adsb_checked_before_mlat(self):
        from readsbstats.collector import _primary_source
        # Both adsb and mlat >= 80% is impossible, but adsb branch is first
        # Verify adsb wins when both are high (degenerate case)
        assert _primary_source(9, 9, 10) == "adsb"


# ---------------------------------------------------------------------------
# _open_flight / _close_flight integration (in-memory DB)
# ---------------------------------------------------------------------------

class TestOpenCloseFlight:
    @pytest.fixture(autouse=True)
    def setup(self):
        _reset_collector_state()
        enrichment.clear_cache()
        self.conn = make_db()
        yield
        self.conn.close()

    def test_open_flight_creates_row(self):
        from readsbstats.collector import _open_flight
        fid = _open_flight(
            self.conn, "aabbcc", 1000, "LOT123", "SP-ABC", "B738",
            None, None, 52.0, 21.0, 35000, 450.0, 150.0, 45.0,
        )
        row = self.conn.execute("SELECT * FROM flights WHERE id = ?", (fid,)).fetchone()
        assert row is not None
        assert row["icao_hex"] == "aabbcc"
        assert row["callsign"] == "LOT123"
        assert row["max_distance_nm"] == 150.0

    def test_open_flight_registers_active(self):
        from readsbstats.collector import _open_flight, _active
        _open_flight(
            self.conn, "aabbcc", 1000, None, None, None,
            None, None, 52.0, 21.0, None, None, None, None,
        )
        assert "aabbcc" in _active

    def test_open_flight_inserts_active_flights_row(self):
        from readsbstats.collector import _open_flight
        fid = _open_flight(
            self.conn, "aabbcc", 1000, None, None, None,
            None, None, 52.0, 21.0, None, None, None, None,
        )
        row = self.conn.execute(
            "SELECT * FROM active_flights WHERE icao_hex = ?", ("aabbcc",)
        ).fetchone()
        assert row is not None
        assert row["flight_id"] == fid

    def test_close_flight_deletes_if_too_few_positions(self):
        """Flight with < MIN_POSITIONS_KEEP total_positions must be deleted on close."""
        from readsbstats.collector import _open_flight, _close_flight
        fid = _open_flight(
            self.conn, "aabbcc", 1000, None, None, None,
            None, None, 52.0, 21.0, None, None, None, None,
        )
        # total_positions stays 0, which is < MIN_POSITIONS_KEEP (default 2)
        with self.conn:
            _close_flight(self.conn, "aabbcc")
        row = self.conn.execute("SELECT * FROM flights WHERE id = ?", (fid,)).fetchone()
        assert row is None

    def test_close_flight_sets_primary_source_adsb(self):
        from readsbstats.collector import _open_flight, _close_flight
        fid = _open_flight(
            self.conn, "aabbcc", 1000, None, None, None,
            None, None, 52.0, 21.0, None, None, None, None,
        )
        # Manually set position counts as if 9 ADS-B + 1 other = total 10
        self.conn.execute(
            "UPDATE flights SET total_positions=10, adsb_positions=9, mlat_positions=0 WHERE id=?",
            (fid,),
        )
        self.conn.commit()
        with self.conn:
            _close_flight(self.conn, "aabbcc")
        row = self.conn.execute("SELECT primary_source FROM flights WHERE id = ?", (fid,)).fetchone()
        assert row["primary_source"] == "adsb"

    def test_close_flight_sets_primary_source_mlat(self):
        from readsbstats.collector import _open_flight, _close_flight
        fid = _open_flight(
            self.conn, "aabbcc", 1000, None, None, None,
            None, None, 52.0, 21.0, None, None, None, None,
        )
        self.conn.execute(
            "UPDATE flights SET total_positions=10, adsb_positions=0, mlat_positions=9 WHERE id=?",
            (fid,),
        )
        self.conn.commit()
        with self.conn:
            _close_flight(self.conn, "aabbcc")
        row = self.conn.execute("SELECT primary_source FROM flights WHERE id = ?", (fid,)).fetchone()
        assert row["primary_source"] == "mlat"

    def test_close_flight_removes_from_active(self):
        from readsbstats.collector import _open_flight, _close_flight, _active
        _open_flight(
            self.conn, "aabbcc", 1000, None, None, None,
            None, None, 52.0, 21.0, None, None, None, None,
        )
        self.conn.execute(
            "UPDATE flights SET total_positions=5 WHERE icao_hex='aabbcc'"
        )
        self.conn.commit()
        with self.conn:
            _close_flight(self.conn, "aabbcc")
        assert "aabbcc" not in _active

    def test_close_unknown_icao_is_noop(self):
        """Closing an ICAO not in _active must not raise."""
        from readsbstats.collector import _close_flight
        with self.conn:
            _close_flight(self.conn, "unknown")  # should not raise

    def test_close_flight_keeps_flagged_with_few_positions(self):
        """Military/interesting flights with < MIN_POSITIONS_KEEP must NOT be deleted."""
        from readsbstats.collector import _open_flight, _close_flight
        fid = _open_flight(
            self.conn, "aabbcc", 1000, None, None, None,
            None, None, 52.0, 21.0, None, None, None, None,
        )
        # 1 position — normally deleted, but aircraft is flagged military
        self.conn.execute(
            "UPDATE flights SET total_positions=1 WHERE id=?", (fid,)
        )
        self.conn.execute(
            "INSERT OR REPLACE INTO aircraft_db (icao_hex, flags) VALUES (?, ?)",
            ("aabbcc", config.FLAG_MILITARY),
        )
        self.conn.commit()
        enrichment.clear_cache()
        with self.conn:
            _close_flight(self.conn, "aabbcc")
        row = self.conn.execute("SELECT * FROM flights WHERE id = ?", (fid,)).fetchone()
        assert row is not None, "Flagged flight should be kept despite few positions"

    def test_close_flight_keeps_adsbx_flagged_with_few_positions(self):
        """Flights flagged via adsbx_overrides must also be kept."""
        from readsbstats.collector import _open_flight, _close_flight
        fid = _open_flight(
            self.conn, "aabbcc", 1000, None, None, None,
            None, None, 52.0, 21.0, None, None, None, None,
        )
        self.conn.execute(
            "UPDATE flights SET total_positions=1 WHERE id=?", (fid,)
        )
        self.conn.execute(
            "INSERT OR REPLACE INTO adsbx_overrides"
            " (icao_hex, flags, first_seen, last_seen) VALUES (?, ?, 1000, 1000)",
            ("aabbcc", config.FLAG_INTERESTING),
        )
        self.conn.commit()
        enrichment.clear_cache()
        with self.conn:
            _close_flight(self.conn, "aabbcc")
        row = self.conn.execute("SELECT * FROM flights WHERE id = ?", (fid,)).fetchone()
        assert row is not None, "ADSBx-flagged flight should be kept despite few positions"

    def test_close_flight_deletes_unflagged_with_few_positions(self):
        """Unflagged flights with < MIN_POSITIONS_KEEP must still be deleted."""
        from readsbstats.collector import _open_flight, _close_flight
        fid = _open_flight(
            self.conn, "aabbcc", 1000, None, None, None,
            None, None, 52.0, 21.0, None, None, None, None,
        )
        # 0 positions, no flags — should be deleted
        with self.conn:
            _close_flight(self.conn, "aabbcc")
        row = self.conn.execute("SELECT * FROM flights WHERE id = ?", (fid,)).fetchone()
        assert row is None

    def test_close_flight_keeps_anonymous_hex_with_few_positions(self):
        """Non-ICAO (anonymous) hex addresses are computed via icao_ranges and
        must be retained even with a single position — the whole point of the
        flag is to surface OPSEC/test sightings at the edge of receiver range."""
        from readsbstats.collector import _open_flight, _close_flight
        # dd85cb falls outside every state-allocated block — see test_icao_ranges.
        fid = _open_flight(
            self.conn, "dd85cb", 1000, None, None, None,
            None, None, 52.0, 21.0, None, None, None, None,
        )
        self.conn.execute("UPDATE flights SET total_positions=1 WHERE id=?", (fid,))
        self.conn.commit()
        enrichment.clear_cache()
        with self.conn:
            _close_flight(self.conn, "dd85cb")
        row = self.conn.execute("SELECT * FROM flights WHERE id = ?", (fid,)).fetchone()
        assert row is not None, "Anonymous hex flight must be kept despite few positions"

    def test_enrich_sets_anonymous_flag_for_non_state_hex(self):
        """_enrich must OR in FLAG_ANONYMOUS purely from the icao_hex, no DB row needed."""
        from readsbstats.collector import _enrich
        enrichment.clear_cache()
        _, _, _, flags, _ = _enrich(self.conn, "dd85cb", None, None)
        assert flags & config.FLAG_ANONYMOUS
        # State-allocated address must not pick it up.
        enrichment.clear_cache()
        _, _, _, flags2, _ = _enrich(self.conn, "488001", None, None)
        assert not (flags2 & config.FLAG_ANONYMOUS)

    def test_close_flight_nulls_mlat_gs_outlier(self):
        """MLAT GS spike >>5×p75 must be nulled and max_gs recomputed at close."""
        from readsbstats.collector import _open_flight, _close_flight
        fid = _open_flight(
            self.conn, "aabbcc", 1000, None, None, None,
            None, None, 52.0, 21.0, None, None, None, None,
        )
        # Insert 1 spike + 11 normal MLAT positions (≥ MLAT_OUTLIER_MIN_READINGS)
        spike_pid = insert_position(self.conn, fid, 1001, lat=52.0, lon=21.0,
                                    gs=724.0, source_type="mlat")
        for i in range(11):
            insert_position(self.conn, fid, 2000 + i * 10, lat=52.0, lon=21.0,
                            gs=70.0, source_type="mlat")
        self.conn.execute(
            "UPDATE flights SET total_positions=12, mlat_positions=12, max_gs=724.0 WHERE id=?",
            (fid,),
        )
        self.conn.commit()
        with self.conn:
            _close_flight(self.conn, "aabbcc")
        spike_gs = self.conn.execute(
            "SELECT gs FROM positions WHERE id = ?", (spike_pid,)
        ).fetchone()[0]
        assert spike_gs is None, "outlier GS must be nulled"
        max_gs = self.conn.execute(
            "SELECT max_gs FROM flights WHERE id = ?", (fid,)
        ).fetchone()[0]
        assert max_gs == pytest.approx(70.0), "max_gs must be recomputed after nulling"

    def test_close_flight_leaves_normal_mlat_gs_intact(self):
        """MLAT flight with uniform GS must not have any values nulled at close."""
        from readsbstats.collector import _open_flight, _close_flight
        fid = _open_flight(
            self.conn, "aabbcc", 1000, None, None, None,
            None, None, 52.0, 21.0, None, None, None, None,
        )
        for i in range(12):
            insert_position(self.conn, fid, 1000 + i * 5, lat=52.0, lon=21.0,
                            gs=70.0 + i, source_type="mlat")
        self.conn.execute(
            "UPDATE flights SET total_positions=12, mlat_positions=12, max_gs=81.0 WHERE id=?",
            (fid,),
        )
        self.conn.commit()
        with self.conn:
            _close_flight(self.conn, "aabbcc")
        nulled = self.conn.execute(
            "SELECT COUNT(*) FROM positions WHERE flight_id = ? AND gs IS NULL", (fid,)
        ).fetchone()[0]
        assert nulled == 0, "no GS values should be nulled in a normal flight"


# ---------------------------------------------------------------------------
# _poll integration — via temp aircraft.json
# ---------------------------------------------------------------------------

class TestPoll:
    @pytest.fixture(autouse=True)
    def setup(self, monkeypatch, tmp_path):
        _reset_collector_state()
        enrichment.clear_cache()
        self.conn = make_db()

        # Point AIRCRAFT_JSON at a temp file we control
        self.json_path = tmp_path / "aircraft.json"
        monkeypatch.setattr("readsbstats.config.AIRCRAFT_JSON", str(self.json_path))
        monkeypatch.setattr("readsbstats.collector.config", config)

        # Suppress notifier calls
        from readsbstats import notifier
        monkeypatch.setattr(notifier, "notify_military",    lambda *a: None)
        monkeypatch.setattr(notifier, "notify_interesting", lambda *a: None)
        monkeypatch.setattr(notifier, "notify_squawk",      lambda *a: None)
        monkeypatch.setattr(notifier, "notify_watchlist",   lambda *a: None)

        yield
        self.conn.close()

    def _write_json(self, aircraft: list, now: float | None = None):
        payload = {"now": now or time.time(), "aircraft": aircraft}
        self.json_path.write_text(json.dumps(payload))

    def test_poll_creates_flight_for_aircraft_with_position(self):
        from readsbstats.collector import _poll
        self._write_json([
            {"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0},
        ])
        _poll(self.conn)
        count = self.conn.execute("SELECT COUNT(*) FROM flights").fetchone()[0]
        assert count == 1

    def test_poll_skips_aircraft_without_lat_lon(self):
        from readsbstats.collector import _poll
        self._write_json([
            {"hex": "aabbcc"},                          # no lat/lon
            {"hex": "ddeeff", "lat": 52.0},             # missing lon
        ])
        _poll(self.conn)
        assert self.conn.execute("SELECT COUNT(*) FROM flights").fetchone()[0] == 0

    def test_poll_skips_aircraft_with_out_of_range_coords(self, monkeypatch):
        """Lat/lon outside valid Earth coordinates must be rejected (corrupted feed).

        Bumps RECEIVER_MAX_RANGE so the range filter can't mask the bug — we want
        to verify the explicit bounds check, not the side-effect of haversine
        returning a large distance for nonsense input.
        """
        from readsbstats.collector import _poll
        monkeypatch.setattr("readsbstats.config.RECEIVER_MAX_RANGE", 99_999)
        self._write_json([
            {"hex": "aabbcc", "lat": 91.0,    "lon": 21.0,   "seen_pos": 0},
            {"hex": "ddeeff", "lat": -91.0,   "lon": 21.0,   "seen_pos": 0},
            {"hex": "112233", "lat": 52.0,    "lon": 181.0,  "seen_pos": 0},
            {"hex": "445566", "lat": 52.0,    "lon": -181.0, "seen_pos": 0},
            {"hex": "778899", "lat": float("nan"), "lon": 21.0, "seen_pos": 0},
            {"hex": "aabb01", "lat": 52.0,    "lon": float("inf"), "seen_pos": 0},
        ])
        _poll(self.conn)
        assert self.conn.execute("SELECT COUNT(*) FROM flights").fetchone()[0] == 0
        assert self.conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0] == 0

    def test_poll_skips_stale_position(self):
        """seen_pos > MAX_SEEN_POS_SEC should be skipped."""
        from readsbstats import config
        from readsbstats.collector import _poll
        self._write_json([
            {"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": config.MAX_SEEN_POS_SEC + 1},
        ])
        _poll(self.conn)
        assert self.conn.execute("SELECT COUNT(*) FROM flights").fetchone()[0] == 0

    def test_poll_handles_null_seen_pos(self):
        """Regression for audit-12 #146 — `seen_pos: null` in aircraft.json was
        causing `None > 60` TypeError that aborted the whole poll cycle via the
        outer `except Exception`, dropping every aircraft for that tick.

        Now: skip just the bad aircraft and process the rest normally.
        """
        from readsbstats.collector import _poll
        self._write_json([
            {"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": None},  # malformed
            {"hex": "ddeeff", "lat": 52.1, "lon": 21.1, "seen_pos": 0},     # normal
        ])
        _poll(self.conn)
        # Bad aircraft skipped, good one still recorded
        rows = self.conn.execute("SELECT icao_hex FROM flights ORDER BY icao_hex").fetchall()
        icaos = [r[0] for r in rows]
        assert "ddeeff" in icaos
        assert "aabbcc" not in icaos

    def test_poll_handles_missing_seen_pos_field(self):
        """When `seen_pos` is absent entirely, treat as stale (skip) — same
        as the explicit-null path. Matches the historical `.get(..., 999)`
        behavior but now without a TypeError fallthrough."""
        from readsbstats.collector import _poll
        self._write_json([
            {"hex": "aabbcc", "lat": 52.0, "lon": 21.0},  # no seen_pos key
            {"hex": "ddeeff", "lat": 52.1, "lon": 21.1, "seen_pos": 0},
        ])
        _poll(self.conn)
        rows = self.conn.execute("SELECT icao_hex FROM flights").fetchall()
        icaos = [r[0] for r in rows]
        assert "ddeeff" in icaos
        assert "aabbcc" not in icaos

    def test_poll_same_aircraft_twice_stays_one_flight(self):
        """Two polls within FLIGHT_GAP_SEC → same flight, just more positions."""
        from readsbstats.collector import _poll
        now = time.time()
        self._write_json([{"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0}], now)
        _poll(self.conn)
        # Advance time slightly, rewrite file so mtime changes
        self.json_path.write_text(json.dumps(
            {"now": now + 10, "aircraft": [{"hex": "aabbcc", "lat": 52.1, "lon": 21.1, "seen_pos": 0}]}
        ))
        _poll(self.conn)
        assert self.conn.execute("SELECT COUNT(*) FROM flights").fetchone()[0] == 1

    def test_poll_gap_creates_new_flight(self, monkeypatch):
        """A gap > FLIGHT_GAP_SEC between positions → two separate flights."""
        from readsbstats import config
        from readsbstats import collector as collector_mod
        from readsbstats.collector import _poll, _active
        gap = config.FLIGHT_GAP_SEC + 60  # 30 min + 60 s
        now = time.time()

        self._write_json([{"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0}], now)
        _poll(self.conn)

        first_flight_id = _active["aabbcc"]["flight_id"]
        # Give the first flight enough positions so it won't be pruned on close
        self.conn.execute(
            "UPDATE flights SET total_positions=5 WHERE id=?", (first_flight_id,)
        )
        self.conn.commit()

        # Write new data with pos_ts advanced by more than FLIGHT_GAP_SEC. The
        # wall clock follows the feed (a feed `now` far ahead of it is
        # distrusted) but stays within the tolerance and below the expiry gap,
        # so the in-ingest gap detection is what closes the first flight.
        future = now + gap
        self.json_path.write_text(json.dumps(
            {"now": future, "aircraft": [{"hex": "aabbcc", "lat": 52.5, "lon": 21.5, "seen_pos": 0}]}
        ))
        monkeypatch.setattr(collector_mod.time, "time", lambda: future - 100)
        _poll(self.conn)

        assert self.conn.execute("SELECT COUNT(*) FROM flights").fetchone()[0] == 2

    def test_poll_strips_mlat_tilde_prefix(self):
        """MLAT hex entries start with ~ — should be stripped for icao_hex storage."""
        from readsbstats.collector import _poll
        self._write_json([{"hex": "~aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0}])
        _poll(self.conn)
        row = self.conn.execute("SELECT icao_hex FROM flights").fetchone()
        assert row is not None
        assert row["icao_hex"] == "aabbcc"

    def test_poll_rejects_malformed_icao_hex(self):
        """Audit 2026-05-26: ICAO must be 6 lowercase hex chars after ~ strip.

        Before the fix the collector accepted any non-empty hex, letting
        corrupt feed data persist arbitrary identifiers into
        flights.icao_hex and pollute joins, watchlist matches, and
        country classification.

        The sentinels 000000 and ffffff are ADS-B placeholders for
        "no transponder address" and are rejected too.
        """
        from readsbstats.collector import _poll
        self._write_json([
            {"hex": "",        "lat": 52.0, "lon": 21.0, "seen_pos": 0},  # empty
            {"hex": "abc",     "lat": 52.0, "lon": 21.0, "seen_pos": 0},  # too short
            {"hex": "abcdefg", "lat": 52.0, "lon": 21.0, "seen_pos": 0},  # too long
            {"hex": "zzzzzz",  "lat": 52.0, "lon": 21.0, "seen_pos": 0},  # non-hex
            {"hex": "000000",  "lat": 52.0, "lon": 21.0, "seen_pos": 0},  # sentinel
            {"hex": "ffffff",  "lat": 52.0, "lon": 21.0, "seen_pos": 0},  # sentinel
            {"hex": "~A1B2C3", "lat": 52.0, "lon": 21.0, "seen_pos": 0},  # valid mlat
        ])
        _poll(self.conn)
        rows = self.conn.execute("SELECT icao_hex FROM flights").fetchall()
        assert [r["icao_hex"] for r in rows] == ["a1b2c3"]

    def test_poll_skips_malformed_numeric_fields(self):
        """Audit 2026-05-26: non-numeric values must not abort the whole
        poll. Two-tier policy:

        * Strict-skip fields (lat, lon, seen_pos, hex): bad value drops
          just that aircraft, with no DB writes.
        * Flexible fields (alt_baro, gs, track, baro_rate, rssi,
          messages, alt_geom): bad value coerces to NULL and the row
          still processes.

        Verifies the coerce-upfront-before-DB-write pattern: bad
        strict-field records produce zero flights AND zero positions
        (no partial writes); flexible-field records persist with NULL.
        """
        from readsbstats.collector import _poll
        self._write_json([
            # Strict-skip failures (each invalid on lat/lon/seen_pos/hex):
            {"hex": "aaaa01", "lat": "not-a-number", "lon": 21.0, "seen_pos": 0},
            {"hex": "aaaa02", "lat": 52.0, "lon": "wrong", "seen_pos": 0},
            {"hex": "aaaa03", "lat": 52.0, "lon": 21.0, "seen_pos": "bad"},
            {"hex": 12345,   "lat": 52.0, "lon": 21.0, "seen_pos": 0},  # non-string hex
            # Flexible-field bad coercion → NULL, row still inserts:
            {"hex": "cccc04", "lat": 52.0, "lon": 21.0, "seen_pos": 0,
             "alt_baro": "cloud"},
            {"hex": "cccc05", "lat": 52.0, "lon": 21.0, "seen_pos": 0, "gs": "fast"},
            # All-good baseline:
            {"hex": "bbbb01", "lat": 52.0, "lon": 21.0, "seen_pos": 0},
            {"hex": "bbbb02", "lat": 52.1, "lon": 21.1, "seen_pos": 0},
            {"hex": "bbbb03", "lat": 52.2, "lon": 21.2, "seen_pos": 0},
        ])
        _poll(self.conn)

        icaos = [r["icao_hex"] for r in self.conn.execute(
            "SELECT icao_hex FROM flights ORDER BY icao_hex"
        ).fetchall()]
        # Strict-skipped IDs absent:
        for skipped in ("aaaa01", "aaaa02", "aaaa03"):
            assert skipped not in icaos
        # Flexible-field rows still landed (NULL on the bad column):
        assert "cccc04" in icaos
        assert "cccc05" in icaos
        # Good baseline intact:
        for good in ("bbbb01", "bbbb02", "bbbb03"):
            assert good in icaos

        # No partial flights from the strict-skip rows: nothing matching
        # aaaa* should have positions either.
        bad_positions = self.conn.execute(
            "SELECT COUNT(*) FROM positions p JOIN flights f ON f.id = p.flight_id "
            "WHERE f.icao_hex LIKE 'aaaa%'"
        ).fetchone()[0]
        assert bad_positions == 0

    def test_poll_source_type_coerces_non_string(self):
        """PY-3 (Audit 2026-05-31): a non-string `type` field must not
        abort the poll. A dict / list / number for `type` is treated as
        missing (NULL) and the rest of the row still processes. For an
        mlat-hex (leading ``~``) the synthetic ``"mlat"`` fallback still
        applies.
        """
        from readsbstats.collector import _poll
        self._write_json([
            # Non-string type for a normal ICAO → source_type = NULL
            {"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0,
             "type": {"x": 1}},
            # Non-string type for an mlat-hex → "mlat" fallback still fires
            {"hex": "~A1B2C3", "lat": 52.1, "lon": 21.1, "seen_pos": 0,
             "type": [1, 2, 3]},
            # Valid baseline so we can verify the others didn't roll it back
            {"hex": "ddeeff", "lat": 52.2, "lon": 21.2, "seen_pos": 0,
             "type": "adsb_icao"},
        ])
        _poll(self.conn)
        from readsbstats import posenc
        rows = self.conn.execute(
            "SELECT f.icao_hex, p.source FROM positions p "
            "JOIN flights f ON f.id = p.flight_id ORDER BY f.icao_hex"
        ).fetchall()
        by_icao = {r["icao_hex"]: posenc.decode_source(r["source"]) for r in rows}
        assert by_icao == {
            "a1b2c3":   "mlat",       # mlat-hex fallback
            "aabbcc":   None,         # non-string → NULL
            "ddeeff":   "adsb_icao",  # baseline preserved
        }

    def test_poll_source_type_caps_oversized_string(self):
        """PY-3: an oversized `type` string must not abort the poll. With the
        v6 schema unknown strings are stored as posenc.OTHER_CODE, so nothing
        unbounded can reach the positions table regardless of feed garbage."""
        from readsbstats import posenc
        from readsbstats.collector import _poll
        self._write_json([
            {"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0,
             "type": "x" * 10_000},
        ])
        _poll(self.conn)
        row = self.conn.execute(
            "SELECT p.source FROM positions p "
            "JOIN flights f ON f.id = p.flight_id WHERE f.icao_hex = 'aabbcc'"
        ).fetchone()
        assert row is not None
        assert row["source"] == posenc.OTHER_CODE
        assert posenc.decode_source(row["source"]) == "other"

    # BE-6 (Audit 2026-05-31): validate the top-level feed shape so a corrupt
    # aircraft.json degrades gracefully (skip bad entries / cycle) instead of
    # raising out of _poll and aborting the whole cycle via main()'s except.

    def test_poll_non_dict_top_level_does_not_raise(self):
        """A top-level JSON array (not the expected object) must not raise —
        _poll returns having written nothing."""
        from readsbstats.collector import _poll
        self.json_path.write_text(json.dumps([{"hex": "aabbcc"}]))
        _poll(self.conn)  # must not raise
        assert self.conn.execute("SELECT COUNT(*) FROM flights").fetchone()[0] == 0

    def test_poll_aircraft_not_a_list(self):
        """A non-list `aircraft` value (corrupt feed) is logged + skipped."""
        from readsbstats.collector import _poll
        self.json_path.write_text(json.dumps({"now": time.time(), "aircraft": "garbage"}))
        _poll(self.conn)  # must not raise
        assert self.conn.execute("SELECT COUNT(*) FROM flights").fetchone()[0] == 0

    def test_poll_skips_non_dict_aircraft_entries(self):
        """Non-dict items inside `aircraft` (string / None / int) are skipped
        per-entry, not aborting the whole poll."""
        from readsbstats.collector import _poll
        self.json_path.write_text(json.dumps({"now": time.time(), "aircraft": [
            "not-a-dict",
            None,
            42,
            {"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0},
        ]}))
        _poll(self.conn)
        icaos = [r["icao_hex"] for r in self.conn.execute(
            "SELECT icao_hex FROM flights").fetchall()]
        assert icaos == ["aabbcc"]

    def test_poll_non_numeric_now_falls_back(self):
        """A non-numeric `now` must not abort the poll — it falls back to
        wall-clock time so positions still record."""
        from readsbstats.collector import _poll
        self.json_path.write_text(json.dumps({"now": "not-a-number", "aircraft": [
            {"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0},
        ]}))
        _poll(self.conn)
        assert self.conn.execute("SELECT COUNT(*) FROM flights").fetchone()[0] == 1

    def test_poll_drops_blank_and_control_characters(self):
        """A blank registration has to be NULL, or the aircraft database never
        fills it; control characters never reach the database."""
        from readsbstats.collector import _poll
        self.json_path.write_text(json.dumps({"now": int(time.time()), "aircraft": [{
            "hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0,
            "r": "  ", "t": "B738\x00", "squawk": " 1234 ", "category": "\x1b"}]}))
        _poll(self.conn)
        row = self.conn.execute(
            "SELECT registration, aircraft_type, squawk, category FROM flights").fetchone()
        assert tuple(row) == (None, "B738", "1234", None)

    def test_poll_normalizes_overlong_feed_strings(self):
        """BE-8: a corrupt/abusive feed must not store unbounded strings.
        callsign≤16, registration≤32, aircraft_type≤16, squawk≤8, category≤16."""
        from readsbstats.collector import _poll
        self._write_json([{
            "hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0,
            "flight": "A" * 30,
            "r": "R" * 50,
            "t": "T" * 30,
            "squawk": "1" * 20,
            "category": "C" * 30,
        }])
        _poll(self.conn)
        row = self.conn.execute(
            "SELECT callsign, registration, aircraft_type, squawk, category "
            "FROM flights WHERE icao_hex = 'aabbcc'"
        ).fetchone()
        assert len(row["callsign"]) == 16
        assert len(row["registration"]) == 32
        assert len(row["aircraft_type"]) == 16
        assert len(row["squawk"]) == 8
        assert len(row["category"]) == 16

    def test_poll_unchanged_file_is_noop(self):
        """If mtime hasn't changed, _poll should not process the file again."""
        from readsbstats.collector import _poll
        self._write_json([{"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0}])
        _poll(self.conn)
        pos_after_first = self.conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0]
        # Call again without touching the file — same mtime
        _poll(self.conn)
        # No new positions inserted — poll was skipped, not merely idempotent
        pos_after_second = self.conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0]
        assert pos_after_second == pos_after_first
        assert self.conn.execute("SELECT COUNT(*) FROM flights").fetchone()[0] == 1

    def test_poll_closes_expired_flights(self, monkeypatch):
        """Aircraft absent for > FLIGHT_GAP_SEC should be closed on the next poll."""
        from readsbstats import config
        from readsbstats.collector import _poll, _active
        now = time.time()
        self._write_json([{"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0}], now)
        _poll(self.conn)

        fid = _active["aabbcc"]["flight_id"]
        # Give it enough positions to survive
        self.conn.execute("UPDATE flights SET total_positions=5 WHERE id=?", (fid,))
        self.conn.commit()

        # Write a future poll with no aircraft but advanced wall-clock time
        # We back-date last_seen in _active to simulate the gap
        _active["aabbcc"]["last_seen"] -= (config.FLIGHT_GAP_SEC + 60)

        # Write a new file (different content so mtime changes) with no aircraft
        self.json_path.write_text(json.dumps({"now": now + config.FLIGHT_GAP_SEC + 60, "aircraft": []}))
        _poll(self.conn)

        assert "aabbcc" not in _active

    def test_poll_skips_position_beyond_max_range(self, monkeypatch):
        """Positions beyond RECEIVER_MAX_RANGE nm must be silently dropped."""
        from readsbstats import config
        from readsbstats.collector import _poll
        monkeypatch.setattr(config, "RECEIVER_MAX_RANGE", 450)
        # Warsaw → London Heathrow ≈ 791 nm — well beyond 450 nm cap
        self._write_json([
            {"hex": "aabbcc", "lat": 51.477, "lon": -0.461, "seen_pos": 0},
        ])
        _poll(self.conn)
        assert self.conn.execute("SELECT COUNT(*) FROM flights").fetchone()[0] == 0

    def test_poll_accepts_position_within_max_range(self, monkeypatch):
        """Positions within RECEIVER_MAX_RANGE nm must be accepted normally."""
        from readsbstats import config
        from readsbstats.collector import _poll
        monkeypatch.setattr(config, "RECEIVER_MAX_RANGE", 450)
        # 52.0, 21.0 is ~14 nm from Warsaw receiver — well within range
        self._write_json([
            {"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0},
        ])
        _poll(self.conn)
        assert self.conn.execute("SELECT COUNT(*) FROM flights").fetchone()[0] == 1

    def test_poll_rejects_ghost_adsb_position(self, monkeypatch):
        """A position implying impossible speed (ghost ADS-B) must be dropped entirely."""
        from readsbstats import config
        from readsbstats.collector import _poll
        monkeypatch.setattr(config, "MAX_SPEED_KTS", 1500)
        now = time.time()

        # First position: real aircraft near Warsaw (~23 nm from receiver)
        self._write_json([
            {"hex": "aabbcc", "lat": 52.6, "lon": 20.75, "seen_pos": 0, "type": "mlat"},
        ], now)
        _poll(self.conn)
        first_dist = self.conn.execute(
            "SELECT max_distance_nm FROM flights WHERE icao_hex='aabbcc'"
        ).fetchone()["max_distance_nm"]

        # Second position 5 s later: ghost at 59.7°N (~449 nm away, ~323 000 kts implied)
        self.json_path.write_text(json.dumps({
            "now": now + 5,
            "aircraft": [
                {"hex": "aabbcc", "lat": 59.7, "lon": 21.5, "seen_pos": 0, "type": "adsb_icao"},
            ],
        }))
        _poll(self.conn)

        row = self.conn.execute(
            "SELECT max_distance_nm, total_positions FROM flights WHERE icao_hex='aabbcc'"
        ).fetchone()
        # Ghost must be dropped — distance and position count must not change
        assert row["max_distance_nm"] == pytest.approx(first_dist)
        assert row["total_positions"] == 1

    def test_poll_accepts_legitimate_fast_position(self, monkeypatch):
        """A fast but physically possible position (< MAX_SPEED_KTS) must be accepted."""
        from readsbstats import config
        from readsbstats.collector import _poll
        monkeypatch.setattr(config, "MAX_SPEED_KTS", 1500)
        now = time.time()

        self._write_json([
            {"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0},
        ], now)
        _poll(self.conn)

        # 60 s later, ~10 nm north ≈ 600 kts — well under 1500 kts
        self.json_path.write_text(json.dumps({
            "now": now + 60,
            "aircraft": [
                {"hex": "aabbcc", "lat": 52.17, "lon": 21.0, "seen_pos": 0},
            ],
        }))
        _poll(self.conn)

        total = self.conn.execute(
            "SELECT total_positions FROM flights WHERE icao_hex='aabbcc'"
        ).fetchone()["total_positions"]
        assert total == 2

    def test_poll_nulls_gs_for_civil_aircraft_above_civil_limit(self, monkeypatch):
        """GS above MAX_GS_CIVIL_KTS for a civil aircraft must be stored as NULL."""
        from readsbstats import config
        from readsbstats.collector import _poll
        monkeypatch.setattr(config, "MAX_GS_CIVIL_KTS", 750)
        monkeypatch.setattr(config, "MAX_GS_MILITARY_KTS", 1800)
        self.conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, flags)"
            " VALUES ('aabbcc', 'SP-ABC', 'A319', 0)"
        )
        self.conn.commit()
        self._write_json([
            {"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0, "gs": 790.0},
        ])
        _poll(self.conn)
        row = self.conn.execute(
            "SELECT p.gs / 10.0 AS gs, f.max_gs FROM positions p JOIN flights f ON f.id = p.flight_id"
            " WHERE f.icao_hex = 'aabbcc'"
        ).fetchone()
        assert row["gs"] is None
        assert row["max_gs"] is None

    def test_poll_keeps_gs_for_civil_aircraft_at_civil_limit(self, monkeypatch):
        """GS exactly at MAX_GS_CIVIL_KTS must be kept (boundary is inclusive)."""
        from readsbstats import config
        from readsbstats.collector import _poll
        monkeypatch.setattr(config, "MAX_GS_CIVIL_KTS", 750)
        monkeypatch.setattr(config, "MAX_GS_MILITARY_KTS", 1800)
        self.conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, flags)"
            " VALUES ('aabbcc', 'SP-ABC', 'A319', 0)"
        )
        self.conn.commit()
        self._write_json([
            {"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0, "gs": 750.0},
        ])
        _poll(self.conn)
        row = self.conn.execute(
            "SELECT p.gs / 10.0 AS gs FROM positions p JOIN flights f ON f.id = p.flight_id"
            " WHERE f.icao_hex = 'aabbcc'"
        ).fetchone()
        assert row["gs"] == pytest.approx(750.0)

    def test_poll_keeps_gs_for_military_aircraft_above_civil_limit(self, monkeypatch):
        """Military aircraft with GS above civil limit but below military limit must keep GS."""
        from readsbstats import config
        from readsbstats.collector import _poll
        monkeypatch.setattr(config, "MAX_GS_CIVIL_KTS", 750)
        monkeypatch.setattr(config, "MAX_GS_MILITARY_KTS", 1800)
        self.conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, flags)"
            " VALUES ('ae0001', 'MIL-1', 'F16', 1)"  # flags=1 = military
        )
        self.conn.commit()
        self._write_json([
            {"hex": "ae0001", "lat": 52.0, "lon": 21.0, "seen_pos": 0, "gs": 1200.0},
        ])
        _poll(self.conn)
        row = self.conn.execute(
            "SELECT p.gs / 10.0 AS gs FROM positions p JOIN flights f ON f.id = p.flight_id"
            " WHERE f.icao_hex = 'ae0001'"
        ).fetchone()
        assert row["gs"] == pytest.approx(1200.0)

    def test_poll_nulls_gs_for_military_aircraft_above_military_limit(self, monkeypatch):
        """GS above MAX_GS_MILITARY_KTS must be nulled even for military aircraft."""
        from readsbstats import config
        from readsbstats.collector import _poll
        monkeypatch.setattr(config, "MAX_GS_CIVIL_KTS", 750)
        monkeypatch.setattr(config, "MAX_GS_MILITARY_KTS", 1800)
        self.conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, flags)"
            " VALUES ('ae0001', 'MIL-1', 'F16', 1)"
        )
        self.conn.commit()
        self._write_json([
            {"hex": "ae0001", "lat": 52.0, "lon": 21.0, "seen_pos": 0, "gs": 1900.0},
        ])
        _poll(self.conn)
        row = self.conn.execute(
            "SELECT p.gs / 10.0 AS gs FROM positions p JOIN flights f ON f.id = p.flight_id"
            " WHERE f.icao_hex = 'ae0001'"
        ).fetchone()
        assert row["gs"] is None

    def test_poll_nulls_gs_for_unknown_aircraft_above_military_limit(self, monkeypatch):
        """Aircraft not in aircraft_db use the military limit (1800 kts)."""
        from readsbstats import config
        from readsbstats.collector import _poll
        monkeypatch.setattr(config, "MAX_GS_CIVIL_KTS", 750)
        monkeypatch.setattr(config, "MAX_GS_MILITARY_KTS", 1800)
        # No aircraft_db row for 'cabbed'
        self._write_json([
            {"hex": "cabbed", "lat": 52.0, "lon": 21.0, "seen_pos": 0, "gs": 1900.0},
        ])
        _poll(self.conn)
        row = self.conn.execute(
            "SELECT p.gs / 10.0 AS gs FROM positions p JOIN flights f ON f.id = p.flight_id"
            " WHERE f.icao_hex = 'cabbed'"
        ).fetchone()
        assert row["gs"] is None

    def test_poll_keeps_gs_for_unknown_aircraft_below_military_limit(self, monkeypatch):
        """Unknown aircraft with GS below military limit (e.g. 800 kts) keep their GS."""
        from readsbstats import config
        from readsbstats.collector import _poll
        monkeypatch.setattr(config, "MAX_GS_CIVIL_KTS", 750)
        monkeypatch.setattr(config, "MAX_GS_MILITARY_KTS", 1800)
        self._write_json([
            {"hex": "cabbed", "lat": 52.0, "lon": 21.0, "seen_pos": 0, "gs": 800.0},
        ])
        _poll(self.conn)
        row = self.conn.execute(
            "SELECT p.gs / 10.0 AS gs FROM positions p JOIN flights f ON f.id = p.flight_id"
            " WHERE f.icao_hex = 'cabbed'"
        ).fetchone()
        assert row["gs"] == pytest.approx(800.0)

    def test_poll_maintains_rollups(self, monkeypatch):
        """Every inserted position must increment grid_daily (both scales)
        and raise coverage_daily within the same transaction. (MIN=1: the
        single-fix hold of A2611-10 is covered by TestRollupStubHold.)"""
        from readsbstats.collector import _poll
        monkeypatch.setattr(config, "MIN_POSITIONS_KEEP", 1)
        self._write_json([
            {"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0},
        ])
        _poll(self.conn)
        n_pos = self.conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0]
        assert n_pos == 1
        fine = self.conn.execute(
            "SELECT SUM(w) FROM grid_daily WHERE scale = 100"
        ).fetchone()[0]
        coarse = self.conn.execute(
            "SELECT SUM(w) FROM grid_daily WHERE scale = 10"
        ).fetchone()[0]
        assert fine == coarse == n_pos
        assert self.conn.execute(
            "SELECT COUNT(*) FROM coverage_daily"
        ).fetchone()[0] == 1

    def test_poll_empty_aircraft_list_leaves_rollups_empty(self):
        """A poll with no aircraft must leave the rollup tables empty (flush no-op)."""
        from readsbstats.collector import _poll
        self._write_json([])
        _poll(self.conn)
        assert self.conn.execute(
            "SELECT COUNT(*) FROM grid_daily"
        ).fetchone()[0] == 0
        assert self.conn.execute(
            "SELECT COUNT(*) FROM coverage_daily"
        ).fetchone()[0] == 0

    def test_poll_flush_failure_rolls_back_positions(self, monkeypatch):
        """flush() runs inside the poll transaction: if it raises, the
        position inserts must roll back with it — rollups and positions
        can never drift apart. Guards against a future 'defensive'
        try/except around flush, which would silently break the invariant.

        Two aircraft: with per-aircraft SAVEPOINTs, releasing the outermost
        savepoint would COMMIT each aircraft on its own (Python's legacy
        transaction mode opens no implicit BEGIN before SAVEPOINT); a single
        aircraft can't tell that apart from a correct outer transaction."""
        from readsbstats import rollups
        from readsbstats.collector import _poll

        def boom(conn, acc):
            raise RuntimeError("flush failed")

        monkeypatch.setattr(rollups, "flush", boom)
        self._write_json([
            {"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0},
            {"hex": "ddeeff", "lat": 52.1, "lon": 21.1, "seen_pos": 0},
        ])
        with pytest.raises(RuntimeError, match="flush failed"):
            _poll(self.conn)
        assert self.conn.execute(
            "SELECT COUNT(*) FROM positions"
        ).fetchone()[0] == 0
        assert self.conn.execute(
            "SELECT COUNT(*) FROM grid_daily"
        ).fetchone()[0] == 0

    def test_poll_survives_huge_track_and_rssi(self):
        """Corrupt feed: finite-but-huge track/rssi must degrade to NULL for
        that field, not OverflowError the whole poll transaction (v6 stores
        them as scaled INTEGERs; v5 REAL columns tolerated any finite float)."""
        from readsbstats.collector import _poll
        self._write_json([
            {"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0,
             "track": 1e300, "rssi": -1e300},
            {"hex": "ddeeff", "lat": 52.1, "lon": 21.1, "seen_pos": 0},
        ])
        _poll(self.conn)
        # both aircraft persisted; the corrupt fields are NULL
        assert self.conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0] == 2
        row = self.conn.execute(
            "SELECT track, rssi FROM positions p JOIN flights f ON f.id = p.flight_id "
            "WHERE f.icao_hex = 'aabbcc'").fetchone()
        assert row["track"] is None and row["rssi"] is None

    # ── A2611-02: feed bounds on the remaining numeric fields ──────────────

    @pytest.mark.parametrize("field,value", [
        ("alt_baro", 1e300),
        ("alt_baro", -1e300),
        ("alt_baro", 200_000),
        ("alt_geom", 1e19),
        ("alt_geom", -5_000),
        ("baro_rate", 1e300),
        ("baro_rate", -60_000),
        ("gs", -50.0),
    ])
    def test_poll_nulls_out_of_range_field_and_keeps_aircraft(self, field, value):
        """A corrupt numeric field degrades to NULL for that field only. The
        aircraft is still recorded and so is its neighbour; before the bounds,
        a huge value raised OverflowError at bind and rolled back the poll."""
        from readsbstats.collector import _poll
        self._write_json([
            {"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0, field: value},
            {"hex": "ddeeff", "lat": 52.1, "lon": 21.1, "seen_pos": 0},
        ])
        _poll(self.conn)
        assert self.conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0] == 2
        row = self.conn.execute(
            f"SELECT p.{field} AS v FROM positions p JOIN flights f ON f.id = p.flight_id "
            "WHERE f.icao_hex = 'aabbcc'").fetchone()
        assert row["v"] is None

    def test_poll_keeps_plausible_alt_and_baro_rate(self):
        """The bounds must not clip real values: high cruise, below-sea-level
        baro altitude, steep descent."""
        from readsbstats.collector import _poll
        self._write_json([
            {"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0,
             "alt_baro": 45_000, "alt_geom": -1_000, "baro_rate": -6_000, "gs": 0.0},
        ])
        _poll(self.conn)
        row = self.conn.execute(
            "SELECT alt_baro, alt_geom, baro_rate, gs FROM positions").fetchone()
        assert (row["alt_baro"], row["alt_geom"], row["baro_rate"], row["gs"]) == (
            45_000, -1_000, -6_000, 0)

    def test_poll_skips_negative_seen_pos_and_accepts_next_fix(self):
        """seen_pos far below zero would stamp the fix a day in the future and
        the strict `pos_ts < last_pos_ts` skip would then drop every real fix
        until that time. The aircraft is skipped instead, and a later normal
        fix opens the flight as usual."""
        from readsbstats import collector
        from readsbstats.collector import _poll
        now = time.time()
        self._write_json([
            {"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": -86400},
        ], now)
        _poll(self.conn)
        assert self.conn.execute("SELECT COUNT(*) FROM flights").fetchone()[0] == 0
        assert "aabbcc" not in collector._active

        collector._last_mtime = 0.0
        self._write_json([
            {"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0},
        ], now + 5)
        _poll(self.conn)
        assert self.conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0] == 1

    def test_poll_tolerates_tiny_negative_seen_pos(self):
        """Rounding jitter (seen_pos slightly below 0) is clamped to 0, not a
        reason to drop the fix."""
        from readsbstats.collector import _poll
        now = float(int(time.time()))      # relative: a fixed epoch ages into the future guard
        self._write_json([
            {"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": -0.5},
        ], now)
        _poll(self.conn)
        row = self.conn.execute("SELECT ts FROM positions").fetchone()
        assert row is not None and row["ts"] == int(now)

    @pytest.mark.parametrize("bad_now", [1e300, -5])
    def test_poll_implausible_feed_now_falls_back_to_wall_clock(self, bad_now):
        """A corrupt `now` would make every pos_ts nonsense (or overflow the
        INTEGER column). Fall back to the wall clock, like a missing `now`."""
        from readsbstats.collector import _poll
        self.json_path.write_text(json.dumps({
            "now": bad_now,
            "aircraft": [{"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0}],
        }))
        _poll(self.conn)
        row = self.conn.execute("SELECT ts FROM positions").fetchone()
        assert row is not None
        assert abs(row["ts"] - time.time()) < 60

    @pytest.mark.parametrize("offset", [2e9, 3600], ids=["2e9", "1h"])
    def test_poll_future_feed_now_falls_back_to_wall_clock(self, offset):
        """A feed `now` far ahead of the wall clock (a Pi that booted with a
        wrong clock, then NTP-corrected) stamps positions in the future; the
        strict `pos_ts < last_pos_ts` skip would then drop every real fix
        until the wall clock catches up. Treat it like an implausible `now`."""
        from readsbstats import collector
        real = time.time()
        self._write_json([
            {"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0},
        ], real + offset)
        collector._poll(self.conn)
        row = self.conn.execute("SELECT ts FROM positions").fetchone()
        assert row is not None
        assert abs(row["ts"] - real) < 60

        # no wedge: the next poll at real time still adds a position
        collector._last_mtime = 0.0
        self._write_json([
            {"hex": "aabbcc", "lat": 52.001, "lon": 21.001, "seen_pos": 0},
        ], time.time() + 5)
        collector._poll(self.conn)
        assert self.conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0] == 2
        assert self.conn.execute("SELECT COUNT(*) FROM flights").fetchone()[0] == 1

    def test_poll_feed_now_within_tolerance_is_honoured(self):
        """A small clock skew (60 s < tolerance) is not corrupt: keep the feed
        `now` so seen_pos arithmetic stays exact."""
        from readsbstats import collector
        now = time.time() + 60
        self._write_json([
            {"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0},
        ], now)
        collector._poll(self.conn)
        row = self.conn.execute("SELECT ts FROM positions").fetchone()
        assert row is not None and row["ts"] == int(now)

    def test_poll_past_feed_now_still_accepted(self):
        """Only a future `now` is distrusted; a slightly old (stale feed) one
        is kept. (Kept well inside the flight gap so expiry doesn't prune the
        one-fix stub.)"""
        from readsbstats import collector
        now = time.time() - 10
        self._write_json([
            {"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0},
        ], now)
        collector._poll(self.conn)
        row = self.conn.execute("SELECT ts FROM positions").fetchone()
        assert row is not None and row["ts"] == int(now)

    def test_poll_bad_feed_now_warning_is_rate_limited(self, caplog):
        """The implausible-`now` warning used to fire every 5 s poll. Both the
        future and the implausible case share one limiter: one line per
        interval, not one per poll."""
        import logging
        from readsbstats import collector
        caplog.set_level(logging.WARNING, logger=collector.log.name)
        for i, bad in enumerate([1e300, time.time() + 3600, 1e300, time.time() + 7200]):
            collector._last_mtime = 0.0
            self._write_json([
                {"hex": "aabbcc", "lat": 52.0 + i * 0.001, "lon": 21.0, "seen_pos": 0},
            ], bad)
            collector._poll(self.conn)
        warns = [r for r in caplog.records if "'now'" in r.getMessage()]
        assert len(warns) == 1

    def test_poll_bad_feed_now_warning_repeats_after_interval(self, caplog, monkeypatch):
        import logging
        from readsbstats import collector
        caplog.set_level(logging.WARNING, logger=collector.log.name)
        clock = [1000.0]
        monkeypatch.setattr(collector.time, "monotonic", lambda: clock[0])
        for step in (0, 5, collector._FEED_NOW_LOG_INTERVAL_SEC + 1):
            clock[0] = 1000.0 + step
            collector._last_mtime = 0.0
            self._write_json([
                {"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0},
            ], 1e300)
            collector._poll(self.conn)
        warns = [r for r in caplog.records if "'now'" in r.getMessage()]
        assert len(warns) == 2


class _PollHarness:
    """Shared fixture for the rollback / isolation tests: in-memory DB, a
    temp aircraft.json, Telegram on with recording notifier stubs."""

    @pytest.fixture(autouse=True)
    def setup(self, monkeypatch, tmp_path):
        from readsbstats import notifier
        _reset_collector_state()
        enrichment.clear_cache()
        self.conn = make_db()
        self.json_path = tmp_path / "aircraft.json"
        monkeypatch.setattr("readsbstats.config.AIRCRAFT_JSON", str(self.json_path))
        monkeypatch.setattr("readsbstats.collector.config", config)
        monkeypatch.setattr(config, "TELEGRAM_TOKEN", "tok")
        monkeypatch.setattr(config, "TELEGRAM_CHAT_ID", "123")
        self.calls = {"mil": [], "sqk": []}
        monkeypatch.setattr(notifier, "notify_military",
                            lambda *a: self.calls["mil"].append(a))
        monkeypatch.setattr(notifier, "notify_interesting", lambda *a: None)
        monkeypatch.setattr(notifier, "notify_anonymous", lambda *a: None)
        monkeypatch.setattr(notifier, "notify_squawk",
                            lambda *a: self.calls["sqk"].append(a))
        monkeypatch.setattr(notifier, "notify_watchlist", lambda *a: None)
        yield
        # Drain while the stubs are still patched: an alert left on the
        # shared queue would reach the next test's stubs, or the real
        # Telegram API once monkeypatch is undone.
        from readsbstats import collector
        collector._drain_notifications(timeout=2.0)
        self.conn.close()

    def _poll(self, aircraft, now=None, wall=None):
        """`wall` pins `time.time()` for this poll. A feed `now` more than
        `_FEED_NOW_FUTURE_TOL_SEC` ahead of the wall clock is distrusted, so a
        test that jumps the feed forward past the flight gap must move the
        wall clock with it (kept within the tolerance, below the expiry gap,
        so the in-ingest gap detection — not the expiry loop — closes it)."""
        from unittest import mock
        from readsbstats import collector
        collector._last_mtime = 0.0   # same-second rewrites must still be read
        self.json_path.write_text(json.dumps(
            {"now": now if now is not None else time.time(), "aircraft": aircraft}))
        if wall is None:
            collector._poll(self.conn)
        else:
            with mock.patch.object(collector.time, "time", return_value=wall):
                collector._poll(self.conn)

    def _boom_flush(self, monkeypatch):
        from readsbstats import rollups

        def boom(conn, acc):
            raise RuntimeError("flush failed")
        monkeypatch.setattr(rollups, "flush", boom)

    def _fail_agg_for(self, monkeypatch, bad_icao, exc=None):
        """Make _update_flight_agg raise for one ICAO only (runs after the
        flight open and the position insert, so there is state to undo)."""
        from readsbstats import collector
        orig = collector._update_flight_agg

        def flaky(conn, flight_id, icao, *a, **k):
            if icao == bad_icao:
                raise exc if exc is not None else ValueError("agg failed")
            return orig(conn, flight_id, icao, *a, **k)
        monkeypatch.setattr(collector, "_update_flight_agg", flaky)

    def _count(self, sql, *params):
        return self.conn.execute(sql, params).fetchone()[0]


class TestPollRollbackState(_PollHarness):
    """A2611-01: when the poll transaction rolls back, the in-memory state
    (_active, _squawk_notified, _notified_icao) must roll back with it."""

    def test_failed_poll_restores_active_and_next_poll_attributes_correctly(
            self, monkeypatch):
        from readsbstats import collector, rollups
        orig_flush = rollups.flush
        self._boom_flush(monkeypatch)
        with pytest.raises(RuntimeError, match="flush failed"):
            self._poll([{"hex": "aaaaaa", "lat": 52.0, "lon": 21.0, "seen_pos": 0}])
        assert collector._active == {}
        assert self._count("SELECT COUNT(*) FROM flights") == 0

        # Flush works again. C is listed first, so it gets the flight id the
        # rolled-back insert of A had used; A's fix must still land on A.
        monkeypatch.setattr(rollups, "flush", orig_flush)
        self._poll([
            {"hex": "cccccc", "lat": 52.3, "lon": 21.3, "seen_pos": 0},
            {"hex": "aaaaaa", "lat": 52.0, "lon": 21.0, "seen_pos": 0},
        ])
        rows = self.conn.execute(
            "SELECT f.icao_hex, p.lat FROM positions p "
            "JOIN flights f ON f.id = p.flight_id ORDER BY f.icao_hex").fetchall()
        assert [(r["icao_hex"], r["lat"]) for r in rows] == [
            ("aaaaaa", 5_200_000), ("cccccc", 5_230_000)]
        assert self.conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert {k: v["flight_id"] for k, v in collector._active.items()} == {
            r["icao_hex"]: r["flight_id"] for r in self.conn.execute(
                "SELECT icao_hex, flight_id FROM active_flights")}

    def test_failed_gap_reopen_restores_previous_flight(self, monkeypatch):
        """A was active with an emergency squawk; the poll that would close
        and reopen it fails. A keeps its old flight id and squawk dedupe."""
        from readsbstats import collector
        # Expiry runs on the wall clock and the gap check on feed time, so a
        # recent first fix plus a feed `now` past the gap reopens the flight
        # without it also expiring.
        t0 = time.time() - 30
        self._poll([{"hex": "aaaaaa", "lat": 52.0, "lon": 21.0, "seen_pos": 0,
                     "squawk": "7700"}], now=t0)
        old = dict(collector._active["aaaaaa"])
        assert old["flight_id"] in collector._squawk_notified

        self._boom_flush(monkeypatch)
        with pytest.raises(RuntimeError, match="flush failed"):
            self._poll([{"hex": "aaaaaa", "lat": 52.0, "lon": 21.0, "seen_pos": 0,
                         "squawk": "7700"}], now=t0 + config.FLIGHT_GAP_SEC + 60)
        assert collector._active["aaaaaa"] == old
        assert collector._squawk_notified == {old["flight_id"]}

    def test_failed_poll_does_not_swallow_first_sighting_alerts(self, monkeypatch):
        """The alerts of a rolled-back poll are dropped with it; the dedupe
        sets must not remember them, so the next good poll sends them."""
        from readsbstats import collector, rollups
        self.conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, flags)"
            " VALUES ('ae0001', 'MIL-1', 'F16', 1)")
        self.conn.commit()
        ac = [{"hex": "ae0001", "lat": 52.0, "lon": 21.0, "seen_pos": 0,
               "squawk": "7700"}]
        orig_flush = rollups.flush
        self._boom_flush(monkeypatch)
        with pytest.raises(RuntimeError):
            self._poll(ac)
        assert collector._notified_icao == set()
        assert collector._squawk_notified == set()

        monkeypatch.setattr(rollups, "flush", orig_flush)
        self._poll(ac)
        collector._drain_notifications(timeout=2.0)
        assert len(self.calls["mil"]) == 1
        assert len(self.calls["sqk"]) == 1

    @pytest.mark.parametrize("exc", [
        sqlite3.OperationalError("database is locked"),
        sqlite3.DatabaseError("database disk image is malformed"),
        sqlite3.InternalError("internal"),
    ], ids=["locked", "malformed", "internal"])
    def test_environment_db_error_is_not_isolated(self, monkeypatch, exc):
        """Locked / disk / corruption errors are not about one aircraft:
        isolating them would make every aircraft wait out busy_timeout in
        turn, or keep writing over a corrupt file. They abort the poll, and
        the state is restored."""
        from readsbstats import collector
        self._fail_agg_for(monkeypatch, "bbbbbb", exc)
        with pytest.raises(type(exc)):
            self._poll([
                {"hex": "aaaaaa", "lat": 52.0, "lon": 21.0, "seen_pos": 0},
                {"hex": "bbbbbb", "lat": 52.1, "lon": 21.1, "seen_pos": 0},
            ])
        assert self._count("SELECT COUNT(*) FROM positions") == 0
        assert collector._active == {}

    def test_data_level_db_error_is_isolated(self, monkeypatch):
        """IntegrityError subclasses DatabaseError but is about this row:
        pins the exact-type check against a broad isinstance(DatabaseError)."""
        from readsbstats import collector
        self._fail_agg_for(monkeypatch, "bbbbbb",
                           sqlite3.IntegrityError("constraint failed"))
        self._poll([
            {"hex": "aaaaaa", "lat": 52.0, "lon": 21.0, "seen_pos": 0},
            {"hex": "bbbbbb", "lat": 52.1, "lon": 21.1, "seen_pos": 0},
        ])
        assert set(collector._active) == {"aaaaaa"}
        assert self._count("SELECT COUNT(*) FROM positions") == 1


class TestPollConcurrentWriter:
    """The poll must wait out busy_timeout when another connection holds the
    write lock, as before the SAVEPOINT change. A deferred BEGIN followed by
    a cache-miss read (`_enrich`) makes the first INSERT a read→write upgrade,
    which SQLite fails immediately with `database is locked` instead of
    invoking the busy handler — dropping the whole poll."""

    @pytest.fixture(autouse=True)
    def setup(self, monkeypatch, tmp_path):
        _reset_collector_state()
        enrichment.clear_cache()      # force the cache-miss reads
        db_path = str(tmp_path / "history.db")
        self.conn = database.connect(db_path)
        self.conn.executescript(database.DDL)
        database._migrate(self.conn)
        self.other = database.connect(db_path)
        self.json_path = tmp_path / "aircraft.json"
        monkeypatch.setattr("readsbstats.config.AIRCRAFT_JSON", str(self.json_path))
        monkeypatch.setattr("readsbstats.collector.config", config)
        yield
        self.other.close()
        self.conn.close()

    def test_poll_waits_for_concurrent_writer(self):
        from readsbstats import collector
        locked = threading.Event()

        def hold_write_lock():
            self.other.execute("BEGIN IMMEDIATE")
            self.other.execute(
                "INSERT INTO watchlist (match_type, value, created_at)"
                " VALUES ('icao', 'abcdef', 0)")
            locked.set()
            time.sleep(0.5)
            self.other.commit()

        t = threading.Thread(target=hold_write_lock)
        t.start()
        assert locked.wait(5)
        self.json_path.write_text(json.dumps({"now": time.time(), "aircraft": [
            {"hex": "aaaaaa", "lat": 52.0, "lon": 21.0, "seen_pos": 0},
            {"hex": "bbbbbb", "lat": 52.1, "lon": 21.1, "seen_pos": 0},
        ]}))
        try:
            collector._poll(self.conn)        # must wait, not raise
        finally:
            t.join()
        assert self.conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0] == 2


class TestRollbackSavepointGuard:
    """`_rollback_savepoint` must re-raise when SQLite already rolled back the
    whole transaction (IOERR/FULL/NOMEM): the savepoint is gone with it, and
    carrying on would let the next write open a fresh implicit transaction."""

    @pytest.fixture(autouse=True)
    def setup(self):
        # default isolation_level, so `in_transaction` tracks BEGIN/ROLLBACK
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute("CREATE TABLE t (x INTEGER)")
        self.conn.commit()
        yield
        self.conn.close()

    def _open_savepoint(self):
        from readsbstats import collector
        self.conn.execute("BEGIN IMMEDIATE")
        self.conn.execute(f"SAVEPOINT {collector._SAVEPOINT}")
        self.conn.execute("INSERT INTO t VALUES (1)")

    def test_reraises_when_whole_transaction_already_rolled_back(self):
        from readsbstats import collector
        self._open_savepoint()
        self.conn.execute("ROLLBACK")       # what SQLite does on IOERR/FULL/NOMEM
        assert not self.conn.in_transaction
        exc = sqlite3.IntegrityError("x")
        with pytest.raises(sqlite3.IntegrityError) as ei:
            collector._rollback_savepoint(self.conn, exc)
        assert ei.value is exc

    def test_live_savepoint_is_rolled_back_and_released(self):
        from readsbstats import collector
        self._open_savepoint()
        assert collector._rollback_savepoint(self.conn, sqlite3.IntegrityError("x")) is None
        assert self.conn.in_transaction          # the poll's transaction lives on
        assert self.conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 0
        with pytest.raises(sqlite3.OperationalError, match="no such savepoint"):
            self.conn.execute(f"RELEASE {collector._SAVEPOINT}")

    def test_env_error_reraises_even_with_live_savepoint(self):
        from readsbstats import collector
        self._open_savepoint()
        exc = sqlite3.OperationalError("database is locked")
        with pytest.raises(sqlite3.OperationalError):
            collector._rollback_savepoint(self.conn, exc)


class TestPollAircraftIsolation(_PollHarness):
    """A2611-01: an unexpected error while ingesting one aircraft rolls back
    only that aircraft (SAVEPOINT); the rest of the poll commits."""

    _A = {"hex": "aaaaaa", "lat": 52.0, "lon": 21.0, "seen_pos": 0}
    _B = {"hex": "bbbbbb", "lat": 52.5, "lon": 21.5, "seen_pos": 0, "squawk": "7700"}
    _C = {"hex": "cccccc", "lat": 52.3, "lon": 21.3, "seen_pos": 0}

    def test_failing_aircraft_is_skipped_and_others_commit(self, monkeypatch):
        from readsbstats import collector
        self._fail_agg_for(monkeypatch, "bbbbbb")
        now = time.time()
        self._poll([self._A, self._B, self._C], now=now)   # must not raise

        assert self._count("SELECT COUNT(*) FROM flights WHERE icao_hex = 'bbbbbb'") == 0
        assert self._count(
            "SELECT COUNT(*) FROM active_flights WHERE icao_hex = 'bbbbbb'") == 0
        assert "bbbbbb" not in collector._active
        assert collector._squawk_notified == set()
        collector._drain_notifications(timeout=2.0)
        assert self.calls["sqk"] == []
        ids = {h: collector._active[h]["flight_id"] for h in ("aaaaaa", "cccccc")}

        self._poll([self._A, self._B, self._C], now=now + 5)
        assert {h: collector._active[h]["flight_id"] for h in ("aaaaaa", "cccccc")} == ids
        assert self._count("SELECT COUNT(*) FROM positions") == 4
        assert self._count("SELECT COUNT(*) FROM flights") == 2

    def test_failing_aircraft_keeps_its_previous_flight(self, monkeypatch):
        from readsbstats import collector
        t0 = time.time() - 30                    # see the gap-reopen note above
        self._poll([self._B], now=t0)
        old = dict(collector._active["bbbbbb"])

        self._fail_agg_for(monkeypatch, "bbbbbb")
        # gap → close + reopen B, which fails
        self._poll([self._A, self._B], now=t0 + config.FLIGHT_GAP_SEC + 60)
        assert collector._active["bbbbbb"] == old
        assert collector._squawk_notified == {old["flight_id"]}
        assert self._count(
            "SELECT flight_id FROM active_flights WHERE icao_hex = 'bbbbbb'"
        ) == old["flight_id"]
        assert self._count("SELECT COUNT(*) FROM flights WHERE icao_hex = 'bbbbbb'") == 1
        assert "aaaaaa" in collector._active

    def test_failure_after_alerts_queued_undoes_them(self, monkeypatch):
        """Fail at the very end of the ingest, after the alerts were queued
        and the dedupe sets updated: all of it must be undone."""
        from readsbstats import collector
        self.conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, flags)"
            " VALUES ('bbbbbb', 'MIL-2', 'C130', 1)")
        self.conn.commit()
        orig = collector._ingest_aircraft

        def late_fail(conn, s, *a):
            result = orig(conn, s, *a)
            if s.icao == "bbbbbb":
                raise ValueError("late failure")
            return result
        monkeypatch.setattr(collector, "_ingest_aircraft", late_fail)

        self._poll([self._A, self._B])
        collector._drain_notifications(timeout=2.0)
        assert self.calls["mil"] == [] and self.calls["sqk"] == []
        assert "bbbbbb" not in collector._notified_icao
        assert collector._squawk_notified == set()
        assert set(collector._active) == {"aaaaaa"}
        assert self._count("SELECT COUNT(*) FROM flights WHERE icao_hex = 'bbbbbb'") == 0

    def test_failing_aircraft_adds_nothing_to_rollups(self, monkeypatch):
        monkeypatch.setattr(config, "MIN_POSITIONS_KEEP", 1)   # no stub hold here
        self._fail_agg_for(monkeypatch, "bbbbbb")
        self._poll([self._A, self._B])
        assert self._count("SELECT SUM(w) FROM grid_daily WHERE scale = 10") == 1
        assert self._count("SELECT COUNT(*) FROM coverage_daily") == 1

    def test_failing_parse_skips_only_that_aircraft(self, monkeypatch):
        from readsbstats import collector
        orig = collector.clean_short_text

        def flaky(value, limit):
            if value == "boom":
                raise RuntimeError("parse failed")
            return orig(value, limit)
        monkeypatch.setattr(collector, "clean_short_text", flaky)
        self._poll([dict(self._A, type="boom"), self._C])
        assert set(collector._active) == {"cccccc"}
        assert self._count("SELECT COUNT(*) FROM positions") == 1

    def test_failing_expiry_close_keeps_that_flight_and_closes_others(
            self, monkeypatch):
        from readsbstats import collector
        self._poll([self._A, self._C])
        # Age both in memory: expiry compares the wall clock with last_seen.
        for state in collector._active.values():
            state["last_seen"] = int(time.time()) - config.FLIGHT_GAP_SEC - 100
        orig = collector._close_flight

        def flaky(conn, icao):
            # Fail *after* the real close ran (state popped, rows deleted),
            # so the rollback has something to undo.
            result = orig(conn, icao)
            if icao == "aaaaaa":
                raise ValueError("close failed")
            return result
        monkeypatch.setattr(collector, "_close_flight", flaky)

        self._poll([])                              # both expire
        assert set(collector._active) == {"aaaaaa"}
        assert {r[0] for r in self.conn.execute(
            "SELECT icao_hex FROM active_flights")} == {"aaaaaa"}

    def test_repeated_failure_logs_one_traceback(self, monkeypatch, caplog):
        import logging
        self._fail_agg_for(monkeypatch, "bbbbbb")
        now = time.time()
        with caplog.at_level(logging.DEBUG, logger="collector"):
            self._poll([self._A, self._B], now=now)
            self._poll([self._A, self._B], now=now + 5)
        tracebacks = [r for r in caplog.records
                      if r.levelno >= logging.ERROR and r.exc_info]
        assert len(tracebacks) == 1
        summaries = [r for r in caplog.records
                     if r.levelno == logging.WARNING and "skipped after errors" in r.getMessage()]
        assert len(summaries) == 1


class TestRollupStubHold(_PollHarness):
    """A2611-10: a fix is added to the rollups only once its flight is sure to
    survive `_close_flight` (>= MIN_POSITIONS_KEEP fixes, or flagged). Until
    then it is held in `_active[icao]["rollup_hold"]`; a deleted stub's fixes
    are dropped, so grid_daily/coverage_daily never count positions that no
    longer exist."""

    _A = {"hex": "aaaaaa", "lat": 52.0, "lon": 21.0, "seen_pos": 0}

    @staticmethod
    def _fix(hex_, lat, lon):
        return {"hex": hex_, "lat": lat, "lon": lon, "seen_pos": 0}

    def _expire_all(self):
        """Age every open flight past the gap and run an empty poll, so the
        expiry loop closes them (it compares the wall clock to last_seen)."""
        from readsbstats import collector
        for st in collector._active.values():
            st["last_seen"] = int(time.time()) - config.FLIGHT_GAP_SEC - 100
        self._poll([])
        assert collector._active == {}

    def _grid_sum(self, scale):
        return self._count(
            "SELECT COALESCE(SUM(w), 0) FROM grid_daily WHERE scale = ?", scale)

    def _assert_rollups_match_positions(self, tol_nm=0.05):
        """grid sums per (scale, day) == positions per day; coverage max_nm per
        (day, bearing bucket) == max over the decoded positions."""
        from collections import Counter
        from readsbstats import geo
        rows = self.conn.execute(
            "SELECT ts, lat / 100000.0 AS lat, lon / 100000.0 AS lon FROM positions"
        ).fetchall()
        per_day = Counter(r["ts"] // 86400 for r in rows)
        for scale in (100, 10):
            got = {d: w for d, w in self.conn.execute(
                "SELECT day, SUM(w) FROM grid_daily WHERE scale = ? GROUP BY day",
                (scale,))}
            assert got == dict(per_day), f"scale {scale}"
        want: dict = {}
        for r in rows:
            d = geo.haversine_nm(config.RECEIVER_LAT, config.RECEIVER_LON,
                                 r["lat"], r["lon"])
            b = geo.bearing(config.RECEIVER_LAT, config.RECEIVER_LON,
                            r["lat"], r["lon"])
            key = (r["ts"] // 86400, int(b) % 360)
            want[key] = max(want.get(key, 0.0), d)
        got_cov = {(d, b): nm for d, b, nm in self.conn.execute(
            "SELECT day, bearing_b, max_nm FROM coverage_daily")}
        assert set(got_cov) == set(want)
        for key, nm in want.items():
            assert got_cov[key] == pytest.approx(nm, abs=tol_nm), key

    def test_unflagged_single_fix_never_counted(self):
        from readsbstats import collector
        self._poll([self._A])
        assert self._count("SELECT COUNT(*) FROM positions") == 1
        assert self._grid_sum(10) == 0 and self._grid_sum(100) == 0
        assert collector._active["aaaaaa"]["rollup_hold"] is not None
        self._expire_all()
        assert self._count("SELECT COUNT(*) FROM flights") == 0
        assert self._count("SELECT COUNT(*) FROM positions") == 0
        assert self._count("SELECT COUNT(*) FROM grid_daily") == 0
        assert self._count("SELECT COUNT(*) FROM coverage_daily") == 0

    def test_two_fix_flight_counted_exactly_once(self):
        from readsbstats import collector
        now = time.time()
        self._poll([self._fix("aaaaaa", 52.0, 21.0)], now=now)
        assert self._grid_sum(10) == 0
        self._poll([self._fix("aaaaaa", 52.001, 21.001)], now=now + 5)
        assert self._grid_sum(10) == 2 and self._grid_sum(100) == 2
        assert collector._active["aaaaaa"]["rollup_hold"] is None
        self._poll([self._fix("aaaaaa", 52.002, 21.002)], now=now + 10)
        assert self._grid_sum(10) == 3 and self._grid_sum(100) == 3
        self._expire_all()
        assert self._count("SELECT COUNT(*) FROM positions") == 3
        assert self._grid_sum(10) == 3 and self._grid_sum(100) == 3
        self._assert_rollups_match_positions()

    def test_two_fix_flight_counted_once_after_expiry(self):
        now = time.time()
        self._poll([self._fix("aaaaaa", 52.0, 21.0)], now=now)
        self._poll([self._fix("aaaaaa", 52.001, 21.001)], now=now + 5)
        self._expire_all()
        assert self._count("SELECT COUNT(*) FROM flights") == 1
        assert self._grid_sum(10) == 2 and self._grid_sum(100) == 2
        self._assert_rollups_match_positions()

    @pytest.mark.parametrize("hex_,flags", [("ae0001", 1), ("dd85cb", None)],
                             ids=["military", "anonymous"])
    def test_flagged_single_fix_kept_and_counted_at_close(self, hex_, flags):
        if flags is not None:
            self.conn.execute(
                "INSERT INTO aircraft_db (icao_hex, registration, type_code, flags)"
                " VALUES (?, 'X-1', 'F16', ?)", (hex_, flags))
            self.conn.commit()
        self._poll([self._fix(hex_, 52.0, 21.0)])
        assert self._grid_sum(10) == 0          # held while the flight is open
        self._expire_all()
        assert self._count("SELECT COUNT(*) FROM flights WHERE icao_hex = ?", hex_) == 1
        assert self._count("SELECT COUNT(*) FROM positions") == 1
        assert self._grid_sum(10) == 1 and self._grid_sum(100) == 1
        assert self._count("SELECT COUNT(*) FROM coverage_daily") == 1
        self._assert_rollups_match_positions()

    def test_gap_close_drops_old_stub_and_counts_new_flight(self):
        from readsbstats import collector
        t0 = time.time() - 30          # see the gap-reopen note in TestPollRollbackState
        self._poll([self._fix("aaaaaa", 52.0, 21.0)], now=t0)
        old_fid = collector._active["aaaaaa"]["flight_id"]
        t1 = t0 + config.FLIGHT_GAP_SEC + 60
        self._poll([self._fix("aaaaaa", 52.5, 21.5)], now=t1, wall=t1 - 100)
        # the old one-fix stub is gone and was never counted; the new fix is held
        assert self._count("SELECT COUNT(*) FROM flights WHERE id = ?", old_fid) == 0
        assert collector._active["aaaaaa"]["flight_id"] != old_fid
        assert self._count("SELECT COUNT(*) FROM positions") == 1
        assert self._grid_sum(10) == 0
        self._poll([self._fix("aaaaaa", 52.501, 21.501)], now=t1 + 5, wall=t1 - 95)
        assert self._count("SELECT COUNT(*) FROM positions") == 2
        assert self._grid_sum(10) == 2 and self._grid_sum(100) == 2
        self._assert_rollups_match_positions()

    def test_gap_close_of_kept_flight_releases_remaining_hold_once(self):
        """A flagged one-fix flight closed by a gap is kept, so its held fix
        is counted at that close (and only once)."""
        self.conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, flags)"
            " VALUES ('ae0001', 'MIL-1', 'F16', 1)")
        self.conn.commit()
        t0 = time.time() - 30
        self._poll([self._fix("ae0001", 52.0, 21.0)], now=t0)
        t1 = t0 + config.FLIGHT_GAP_SEC + 60
        self._poll([self._fix("ae0001", 52.5, 21.5)], now=t1, wall=t1 - 100)
        assert self._count("SELECT COUNT(*) FROM flights") == 2
        assert self._grid_sum(10) == 1          # old stub released, new one held
        self._poll([self._fix("ae0001", 52.501, 21.501)], now=t1 + 5, wall=t1 - 95)
        assert self._grid_sum(10) == 3
        self._assert_rollups_match_positions()

    def test_failure_after_hold_append_restores_hold(self, monkeypatch):
        """The aircraft's 2nd fix fails after `_ingest_aircraft` extended the
        hold (and would have released it): the savepoint rollback must restore
        the hold, and the retry counts each fix exactly once."""
        from readsbstats import collector
        now = time.time()
        self._poll([self._fix("aaaaaa", 52.0, 21.0)], now=now)
        hold_before = collector._active["aaaaaa"]["rollup_hold"]
        assert len(hold_before) == 1

        orig = collector._ingest_aircraft

        def late_fail(conn, s, *a):
            result = orig(conn, s, *a)
            raise ValueError("late failure")
        monkeypatch.setattr(collector, "_ingest_aircraft", late_fail)
        self._poll([self._fix("aaaaaa", 52.001, 21.001)], now=now + 5)
        assert collector._active["aaaaaa"]["rollup_hold"] == hold_before
        assert self._grid_sum(10) == 0 and self._count("SELECT COUNT(*) FROM positions") == 1

        monkeypatch.setattr(collector, "_ingest_aircraft", orig)
        self._poll([self._fix("aaaaaa", 52.001, 21.001)], now=now + 5)
        assert self._count("SELECT COUNT(*) FROM positions") == 2
        assert self._grid_sum(10) == 2 and self._grid_sum(100) == 2
        self._assert_rollups_match_positions()

    def test_agg_failure_on_second_fix_keeps_hold_and_counts_once(self, monkeypatch):
        from readsbstats import collector
        orig = collector._update_flight_agg
        calls = {"n": 0}

        def flaky(conn, flight_id, icao, *a, **k):
            if icao == "aaaaaa":
                calls["n"] += 1
                if calls["n"] == 2:
                    raise ValueError("agg failed")
            return orig(conn, flight_id, icao, *a, **k)
        monkeypatch.setattr(collector, "_update_flight_agg", flaky)
        now = time.time()
        self._poll([self._fix("aaaaaa", 52.0, 21.0)], now=now)
        self._poll([self._fix("aaaaaa", 52.001, 21.001)], now=now + 5)   # fails
        assert len(collector._active["aaaaaa"]["rollup_hold"]) == 1
        assert self._grid_sum(10) == 0
        self._poll([self._fix("aaaaaa", 52.001, 21.001)], now=now + 5)   # retry
        assert self._grid_sum(10) == 2
        self._poll([self._fix("aaaaaa", 52.002, 21.002)], now=now + 10)
        assert self._grid_sum(10) == 3
        self._assert_rollups_match_positions()

    def test_poll_rollback_restores_hold(self, monkeypatch):
        from readsbstats import collector, rollups
        orig_flush = rollups.flush
        now = time.time()
        self._poll([self._fix("aaaaaa", 52.0, 21.0)], now=now)
        self._boom_flush(monkeypatch)
        with pytest.raises(RuntimeError, match="flush failed"):
            self._poll([self._fix("aaaaaa", 52.001, 21.001)], now=now + 5)
        assert len(collector._active["aaaaaa"]["rollup_hold"]) == 1
        assert self._count("SELECT COUNT(*) FROM positions") == 1

        monkeypatch.setattr(rollups, "flush", orig_flush)
        self._poll([self._fix("aaaaaa", 52.001, 21.001)], now=now + 5)
        assert self._grid_sum(10) == 2
        self._assert_rollups_match_positions()

    def test_poll_rollback_after_release_does_not_double_count(self, monkeypatch):
        from readsbstats import collector, rollups
        orig_flush = rollups.flush
        now = time.time()
        self._poll([self._fix("aaaaaa", 52.0, 21.0)], now=now)
        self._poll([self._fix("aaaaaa", 52.001, 21.001)], now=now + 5)   # released
        assert collector._active["aaaaaa"]["rollup_hold"] is None
        self._boom_flush(monkeypatch)
        with pytest.raises(RuntimeError):
            self._poll([self._fix("aaaaaa", 52.002, 21.002)], now=now + 10)
        assert collector._active["aaaaaa"]["rollup_hold"] is None
        monkeypatch.setattr(rollups, "flush", orig_flush)
        self._poll([self._fix("aaaaaa", 52.002, 21.002)], now=now + 10)
        assert self._grid_sum(10) == 3
        self._assert_rollups_match_positions()

    def test_failing_expiry_close_keeps_hold_for_retry(self, monkeypatch):
        """A flagged stub whose expiry close fails stays open with its hold;
        the retry then counts the fix exactly once."""
        from readsbstats import collector
        self.conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, flags)"
            " VALUES ('ae0001', 'MIL-1', 'F16', 1)")
        self.conn.commit()
        self._poll([self._fix("ae0001", 52.0, 21.0)])
        orig = collector._close_flight

        def flaky(conn, icao):
            res = orig(conn, icao)
            raise ValueError("close failed")
        monkeypatch.setattr(collector, "_close_flight", flaky)
        for st in collector._active.values():
            st["last_seen"] = int(time.time()) - config.FLIGHT_GAP_SEC - 100
        self._poll([])
        assert len(collector._active["ae0001"]["rollup_hold"]) == 1
        assert self._grid_sum(10) == 0

        monkeypatch.setattr(collector, "_close_flight", orig)
        self._poll([])
        assert collector._active == {}
        assert self._grid_sum(10) == 1
        self._assert_rollups_match_positions()

    def test_load_active_rebuilds_hold_for_open_stub(self):
        from readsbstats import collector, geo
        now = time.time()
        self._poll([self._fix("aaaaaa", 52.0, 21.0)], now=now)
        collector._active.clear()               # simulate a restart
        collector._load_active(self.conn)
        hold = collector._active["aaaaaa"]["rollup_hold"]
        assert isinstance(hold, tuple) and len(hold) == 1
        ts, lat, lon, dist, bearing = hold[0]
        assert ts == int(now)
        assert (lat, lon) == (pytest.approx(52.0), pytest.approx(21.0))
        assert dist == pytest.approx(geo.haversine_nm(
            config.RECEIVER_LAT, config.RECEIVER_LON, 52.0, 21.0))
        assert bearing == pytest.approx(geo.bearing(
            config.RECEIVER_LAT, config.RECEIVER_LON, 52.0, 21.0))

        self._poll([self._fix("aaaaaa", 52.001, 21.001)], now=now + 5)
        assert self._grid_sum(10) == 2 and self._grid_sum(100) == 2
        self._assert_rollups_match_positions()

    def test_load_active_stub_expiring_after_restart_is_not_counted(self):
        from readsbstats import collector
        self._poll([self._A])
        collector._active.clear()
        collector._load_active(self.conn)
        self._expire_all()
        assert self._count("SELECT COUNT(*) FROM flights") == 0
        assert self._count("SELECT COUNT(*) FROM grid_daily") == 0

    def test_load_active_released_flight_has_no_hold(self):
        from readsbstats import collector
        now = time.time()
        self._poll([self._fix("aaaaaa", 52.0, 21.0)], now=now)
        self._poll([self._fix("aaaaaa", 52.001, 21.001)], now=now + 5)
        collector._active.clear()
        collector._load_active(self.conn)
        assert collector._active["aaaaaa"]["rollup_hold"] is None
        self._poll([self._fix("aaaaaa", 52.002, 21.002)], now=now + 10)
        assert self._grid_sum(10) == 3
        self._assert_rollups_match_positions()

    def test_min_positions_keep_one_counts_immediately(self, monkeypatch):
        monkeypatch.setattr(config, "MIN_POSITIONS_KEEP", 1)
        self._poll([self._A])
        assert self._grid_sum(10) == 1
        self._expire_all()
        assert self._grid_sum(10) == 1
        self._assert_rollups_match_positions()

    def test_min_positions_keep_three_holds_two_fixes(self, monkeypatch):
        monkeypatch.setattr(config, "MIN_POSITIONS_KEEP", 3)
        now = time.time()
        for i in range(2):
            self._poll([self._fix("aaaaaa", 52.0 + i * 0.001, 21.0)], now=now + 5 * i)
        assert self._grid_sum(10) == 0
        self._poll([self._fix("aaaaaa", 52.002, 21.0)], now=now + 10)
        assert self._grid_sum(10) == 3
        self._assert_rollups_match_positions()

    def test_invariant_rollups_equal_positions(self, monkeypatch):
        """Seeded simulation: stubs, normal flights, ghost jumps (accepted as
        a flight's first fix, rejected mid-flight, or out of range), gaps that
        close flights both on re-sighting and by expiry, flagged hexes, and a
        UTC-midnight crossing. After everything is closed, the rollups must
        equal what the surviving positions imply."""
        import random
        import types
        from readsbstats import collector

        clock = [20_000 * 86400 - 20_000.0]       # ~5.5 h before a UTC midnight
        monkeypatch.setattr(collector, "time", types.SimpleNamespace(
            time=lambda: clock[0], sleep=time.sleep, monotonic=time.monotonic))
        for hx, fl in (("ae0001", 1), ("ae0002", 1)):
            self.conn.execute(
                "INSERT INTO aircraft_db (icao_hex, registration, type_code, flags)"
                " VALUES (?, 'M', 'F16', ?)", (hx, fl))
        self.conn.commit()

        rng = random.Random(1234)
        hexes = [f"{0x400000 + i * 7:06x}" for i in range(30)] + \
                ["ae0001", "ae0002", "dd85cb", "dd85cc"]
        st = {h: {"lat": 52.0 + rng.uniform(-1, 1), "lon": 21.0 + rng.uniform(-1, 1),
                  "left": 0, "sleep": rng.randint(0, 20)} for h in hexes}
        days = set()
        for _ in range(700):
            clock[0] += 2000 if rng.random() < 0.03 else 10
            ac = []
            for h, s in st.items():
                if s["left"] == 0:
                    if s["sleep"] > 0:
                        s["sleep"] -= 1
                        continue
                    s["left"] = rng.choice([1, 1, 1, 2, 3, 10, 25])
                s["left"] -= 1
                if s["left"] == 0:
                    s["sleep"] = rng.choice([2, 40, 400])
                s["lat"] += rng.uniform(-0.003, 0.003)
                s["lon"] += rng.uniform(-0.003, 0.003)
                lat, lon = s["lat"], s["lon"]
                if rng.random() < 0.05:          # ghost jump, not kept by the hex
                    lat += rng.choice([-1, 1]) * rng.uniform(0.5, 9.0)
                ac.append({"hex": h, "lat": lat, "lon": lon,
                           "seen_pos": rng.choice([0, 0, 1, 2])})
            self._poll(ac, now=clock[0])
            days.add(int(clock[0]) // 86400)

        clock[0] += 3 * config.FLIGHT_GAP_SEC
        self._poll([], now=clock[0])
        assert collector._active == {}
        assert self._count("SELECT COUNT(*) FROM active_flights") == 0
        assert len(days) >= 2
        assert self._count("SELECT COUNT(*) FROM positions") > 300
        assert self._count("SELECT COUNT(*) FROM flights") > 20
        self._assert_rollups_match_positions()


class TestGsCrossValidation:
    """GS cross-validation: null gs when it disagrees with position-derived speed."""

    @pytest.fixture(autouse=True)
    def setup(self, tmp_path, monkeypatch):
        _reset_collector_state()
        enrichment.clear_cache()
        from readsbstats import config
        from readsbstats import notifier
        from readsbstats.collector import _poll
        self.conn = make_db()
        self._poll = _poll
        json_path = tmp_path / "aircraft.json"
        monkeypatch.setattr("readsbstats.config.AIRCRAFT_JSON", str(json_path))
        monkeypatch.setattr(config, "MAX_GS_CIVIL_KTS", 750)
        monkeypatch.setattr(config, "MAX_GS_MILITARY_KTS", 1800)
        monkeypatch.setattr(config, "MAX_GS_DEVIATION_KTS", 100)
        monkeypatch.setattr(config, "MAX_GS_ACCEL_KTS_S", 8.0)
        monkeypatch.setattr(notifier, "notify_military",    lambda *a: None)
        monkeypatch.setattr(notifier, "notify_interesting", lambda *a: None)
        monkeypatch.setattr(notifier, "notify_squawk",      lambda *a: None)
        monkeypatch.setattr(notifier, "notify_watchlist",   lambda *a: None)
        self.json_path = json_path
        self.now = time.time()
        yield
        self.conn.close()

    def _write(self, aircraft, ts=None):
        ts = ts or self.now
        self.json_path.write_text(json.dumps({"now": ts, "aircraft": aircraft}))

    def _gs_in_position(self, icao):
        return self.conn.execute(
            "SELECT p.gs / 10.0 AS gs FROM positions p JOIN flights f ON f.id = p.flight_id"
            " WHERE f.icao_hex = ? ORDER BY p.ts DESC LIMIT 1",
            (icao,),
        ).fetchone()["gs"]

    def test_gs_nulled_when_deviation_exceeds_threshold(self, monkeypatch):
        """GS much higher than position-derived speed (dt≥30s) must be nulled."""
        # First position
        self._write([{"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0, "gs": 550.0}],
                    self.now)
        self._poll(self.conn)
        # Second position 37s later: ~550 kts implied, but reports 700 kts
        # (700 - 550 = 150 kts deviation > 100 threshold)
        self._write(
            [{"hex": "aabbcc", "lat": 52.09422, "lon": 21.0, "seen_pos": 0, "gs": 700.0}],
            self.now + 37,
        )
        self._poll(self.conn)
        assert self._gs_in_position("aabbcc") is None

    def test_gs_kept_when_deviation_within_threshold(self, monkeypatch):
        """GS close to position-derived speed must be kept."""
        self._write([{"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0, "gs": 550.0}],
                    self.now)
        self._poll(self.conn)
        # Implied ≈ 550, reports 560 — only 10 kts off
        self._write(
            [{"hex": "aabbcc", "lat": 52.09422, "lon": 21.0, "seen_pos": 0, "gs": 560.0}],
            self.now + 37,
        )
        self._poll(self.conn)
        assert self._gs_in_position("aabbcc") == pytest.approx(560.0)

    def test_gs_not_cross_validated_when_dt_below_minimum(self, monkeypatch):
        """Short dt (< 30s) skips cross-validation to avoid position-noise false positives."""
        self._write([{"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0, "gs": 550.0}],
                    self.now)
        self._poll(self.conn)
        # 5s later, ~0.764 nm north (≈550 kts implied): reports 700 kts (150 kts off)
        # Cross-validation is skipped because dt=5 < 30 — gs must be kept as-is
        self._write(
            [{"hex": "aabbcc", "lat": 52.01273, "lon": 21.0, "seen_pos": 0, "gs": 700.0}],
            self.now + 5,
        )
        self._poll(self.conn)
        assert self._gs_in_position("aabbcc") == pytest.approx(700.0)

    def test_max_gs_in_flight_not_updated_when_gs_nulled_by_xval(self, monkeypatch):
        """Flight max_gs must not be updated when GS is nulled by cross-validation."""
        self._write([{"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0, "gs": 550.0}],
                    self.now)
        self._poll(self.conn)
        self._write(
            [{"hex": "aabbcc", "lat": 52.09422, "lon": 21.0, "seen_pos": 0, "gs": 700.0}],
            self.now + 37,
        )
        self._poll(self.conn)
        max_gs = self.conn.execute(
            "SELECT max_gs FROM flights WHERE icao_hex = 'aabbcc'"
        ).fetchone()["max_gs"]
        assert max_gs == pytest.approx(550.0)


# ---------------------------------------------------------------------------
# MLAT GS acceleration filter
# ---------------------------------------------------------------------------

class TestMlatGsAccelFilter:
    """MLAT positions with physically impossible acceleration must have GS nulled."""

    @pytest.fixture(autouse=True)
    def setup(self, tmp_path, monkeypatch):
        _reset_collector_state()
        enrichment.clear_cache()
        from readsbstats import config, notifier
        from readsbstats.collector import _poll
        self.conn = make_db()
        self._poll = _poll
        json_path = tmp_path / "aircraft.json"
        monkeypatch.setattr("readsbstats.config.AIRCRAFT_JSON", str(json_path))
        monkeypatch.setattr(config, "MAX_GS_CIVIL_KTS", 750)
        monkeypatch.setattr(config, "MAX_GS_MILITARY_KTS", 1800)
        monkeypatch.setattr(config, "MAX_GS_ACCEL_KTS_S", 8.0)
        monkeypatch.setattr(notifier, "notify_military",    lambda *a: None)
        monkeypatch.setattr(notifier, "notify_interesting", lambda *a: None)
        monkeypatch.setattr(notifier, "notify_squawk",      lambda *a: None)
        monkeypatch.setattr(notifier, "notify_watchlist",   lambda *a: None)
        self.json_path = json_path
        self.now = time.time()
        yield
        self.conn.close()

    def _write(self, aircraft, ts=None):
        ts = ts or self.now
        self.json_path.write_text(json.dumps({"now": ts, "aircraft": aircraft}))

    def _gs_at(self, icao, idx=-1):
        """Return GS from stored position at given index (default: latest)."""
        rows = self.conn.execute(
            "SELECT p.gs / 10.0 AS gs FROM positions p JOIN flights f ON f.id = p.flight_id"
            " WHERE f.icao_hex = ? ORDER BY p.ts",
            (icao,),
        ).fetchall()
        return rows[idx]["gs"]

    def test_mlat_spike_gs_nulled(self):
        """MLAT position with GS jumping from 90→700 in 7s must have GS nulled."""
        self._write([{"hex": "aabbcc", "lat": 52.0, "lon": 21.0,
                       "seen_pos": 0, "gs": 90.0, "type": "mlat"}], self.now)
        self._poll(self.conn)
        # 7 seconds later: gs jumps to 700 — accel = 610/7 = 87 kts/s >> 8
        self._write([{"hex": "aabbcc", "lat": 52.001, "lon": 21.001,
                       "seen_pos": 0, "gs": 700.0, "type": "mlat"}], self.now + 7)
        self._poll(self.conn)
        assert self._gs_at("aabbcc") is None

    def test_mlat_spike_max_gs_not_updated(self):
        """Flight max_gs must not increase from a spike that gets nulled."""
        self._write([{"hex": "aabbcc", "lat": 52.0, "lon": 21.0,
                       "seen_pos": 0, "gs": 90.0, "type": "mlat"}], self.now)
        self._poll(self.conn)
        self._write([{"hex": "aabbcc", "lat": 52.001, "lon": 21.001,
                       "seen_pos": 0, "gs": 700.0, "type": "mlat"}], self.now + 7)
        self._poll(self.conn)
        max_gs = self.conn.execute(
            "SELECT max_gs FROM flights WHERE icao_hex = 'aabbcc'"
        ).fetchone()["max_gs"]
        assert max_gs == pytest.approx(90.0)

    def test_mlat_moderate_accel_kept(self):
        """MLAT GS change within threshold (7 kts/s) must be kept."""
        self._write([{"hex": "aabbcc", "lat": 52.0, "lon": 21.0,
                       "seen_pos": 0, "gs": 90.0, "type": "mlat"}], self.now)
        self._poll(self.conn)
        # 5s later: gs=125 — accel = 35/5 = 7.0 kts/s < 8.0 threshold
        self._write([{"hex": "aabbcc", "lat": 52.001, "lon": 21.001,
                       "seen_pos": 0, "gs": 125.0, "type": "mlat"}], self.now + 5)
        self._poll(self.conn)
        assert self._gs_at("aabbcc") == pytest.approx(125.0)

    def test_mlat_exactly_at_threshold_kept(self):
        """MLAT GS acceleration exactly at the limit must be kept (not strict >)."""
        self._write([{"hex": "aabbcc", "lat": 52.0, "lon": 21.0,
                       "seen_pos": 0, "gs": 100.0, "type": "mlat"}], self.now)
        self._poll(self.conn)
        # 5s later: gs=140 — accel = 40/5 = 8.0 kts/s exactly at threshold
        self._write([{"hex": "aabbcc", "lat": 52.001, "lon": 21.001,
                       "seen_pos": 0, "gs": 140.0, "type": "mlat"}], self.now + 5)
        self._poll(self.conn)
        assert self._gs_at("aabbcc") == pytest.approx(140.0)

    def test_adsb_same_accel_not_filtered(self):
        """ADS-B positions must NOT be filtered by the acceleration limiter."""
        self._write([{"hex": "aabbcc", "lat": 52.0, "lon": 21.0,
                       "seen_pos": 0, "gs": 90.0, "type": "adsb_icao"}], self.now)
        self._poll(self.conn)
        # Same spike as MLAT test, but source is adsb_icao — must keep GS
        self._write([{"hex": "aabbcc", "lat": 52.001, "lon": 21.001,
                       "seen_pos": 0, "gs": 700.0, "type": "adsb_icao"}], self.now + 7)
        self._poll(self.conn)
        assert self._gs_at("aabbcc") == pytest.approx(700.0)

    def test_first_mlat_position_no_prev_gs_not_filtered(self):
        """First position of a flight has no prev GS — must not be filtered."""
        self._write([{"hex": "aabbcc", "lat": 52.0, "lon": 21.0,
                       "seen_pos": 0, "gs": 400.0, "type": "mlat"}], self.now)
        self._poll(self.conn)
        assert self._gs_at("aabbcc") == pytest.approx(400.0)

    def test_mlat_spike_recovery_next_good_gs_kept(self):
        """After a spike is nulled, the next normal GS must be kept."""
        self._write([{"hex": "aabbcc", "lat": 52.0, "lon": 21.0,
                       "seen_pos": 0, "gs": 90.0, "type": "mlat"}], self.now)
        self._poll(self.conn)
        # Spike at +7s
        self._write([{"hex": "aabbcc", "lat": 52.001, "lon": 21.001,
                       "seen_pos": 0, "gs": 700.0, "type": "mlat"}], self.now + 7)
        self._poll(self.conn)
        # Recovery at +14s — back to normal
        self._write([{"hex": "aabbcc", "lat": 52.002, "lon": 21.002,
                       "seen_pos": 0, "gs": 95.0, "type": "mlat"}], self.now + 14)
        self._poll(self.conn)
        assert self._gs_at("aabbcc") == pytest.approx(95.0)

    def test_prev_gs_not_advanced_on_nulled_spike(self):
        """When a spike GS is nulled, prev_gs must NOT be updated to the spike value.
        Otherwise the next normal reading would compare against the spike and appear valid."""
        self._write([{"hex": "aabbcc", "lat": 52.0, "lon": 21.0,
                       "seen_pos": 0, "gs": 90.0, "type": "mlat"}], self.now)
        self._poll(self.conn)
        # Spike: 90→700 in 5s — nulled
        self._write([{"hex": "aabbcc", "lat": 52.001, "lon": 21.001,
                       "seen_pos": 0, "gs": 700.0, "type": "mlat"}], self.now + 5)
        self._poll(self.conn)
        # If prev_gs was updated to 700, this would also be filtered: |700-650|/5 = 10 > 8
        # But if prev_gs stayed at 90, it's also filtered: |90-650|/5 = 112 > 8 → nulled
        self._write([{"hex": "aabbcc", "lat": 52.002, "lon": 21.002,
                       "seen_pos": 0, "gs": 650.0, "type": "mlat"}], self.now + 10)
        self._poll(self.conn)
        assert self._gs_at("aabbcc") is None

    def test_mlat_deceleration_spike_also_caught(self):
        """Spike in the other direction (high→low→high) must also be caught."""
        self._write([{"hex": "aabbcc", "lat": 52.0, "lon": 21.0,
                       "seen_pos": 0, "gs": 400.0, "type": "mlat"}], self.now)
        self._poll(self.conn)
        # 5s later: gs drops to 10 — accel = 390/5 = 78 kts/s
        self._write([{"hex": "aabbcc", "lat": 52.001, "lon": 21.001,
                       "seen_pos": 0, "gs": 10.0, "type": "mlat"}], self.now + 5)
        self._poll(self.conn)
        assert self._gs_at("aabbcc") is None

    def test_mlat_accel_normal_after_hard_limit_nulls_gs(self, monkeypatch):
        """After the hard-limit filter nulls a GS, the next normal MLAT position
        must not be falsely flagged. last_gs stays at the pre-null value."""
        monkeypatch.setattr(config, "MAX_GS_CIVIL_KTS", 750)
        self.conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, flags)"
            " VALUES ('aabbcc', 'SP-ABC', 'A319', 0)"
        )
        self.conn.commit()
        # Position 1: gs=400
        self._write([{"hex": "aabbcc", "lat": 52.0, "lon": 21.0,
                       "seen_pos": 0, "gs": 400.0, "type": "mlat"}], self.now)
        self._poll(self.conn)
        # Position 2: gs=800 — nulled by hard-limit (>750 civil), last_gs stays 400
        self._write([{"hex": "aabbcc", "lat": 52.001, "lon": 21.001,
                       "seen_pos": 0, "gs": 800.0, "type": "mlat"}], self.now + 5)
        self._poll(self.conn)
        # Position 3: gs=420 — accel from last_gs=400: |420-400|/5 = 4 kts/s < 8 → kept
        self._write([{"hex": "aabbcc", "lat": 52.002, "lon": 21.002,
                       "seen_pos": 0, "gs": 420.0, "type": "mlat"}], self.now + 10)
        self._poll(self.conn)
        assert self._gs_at("aabbcc") == pytest.approx(420.0)

    def test_mlat_accel_normal_after_cross_validation_nulls_gs(self, monkeypatch):
        """After cross-validation nulls a GS, the next normal MLAT position
        must compare against the last valid GS, not the nulled one."""
        monkeypatch.setattr(config, "MAX_GS_DEVIATION_KTS", 100)
        # Position 1: gs=200 at known location
        self._write([{"hex": "aabbcc", "lat": 52.0, "lon": 21.0,
                       "seen_pos": 0, "gs": 200.0, "type": "mlat"}], self.now)
        self._poll(self.conn)
        # Position 2: 37s later, ~200 kts implied, but reports 500 (300 kts deviation > 100)
        # → cross-validation nulls gs, last_gs stays 200
        self._write([{"hex": "aabbcc", "lat": 52.09422, "lon": 21.0,
                       "seen_pos": 0, "gs": 500.0, "type": "mlat"}], self.now + 37)
        self._poll(self.conn)
        # Position 3: gs=210 — accel from last_gs=200: |210-200|/5 = 2 kts/s → kept
        self._write([{"hex": "aabbcc", "lat": 52.095, "lon": 21.001,
                       "seen_pos": 0, "gs": 210.0, "type": "mlat"}], self.now + 42)
        self._poll(self.conn)
        assert self._gs_at("aabbcc") == pytest.approx(210.0)

    def test_mlat_accel_window_matches_last_valid_gs(self):
        """Audit 17: acceleration must be measured over the time since the last
        *valid* GS, not the last *sample*. After a nulled middle sample, the
        gs-delta spans two intervals; dividing it by a one-interval dt (the old
        bug) inflates the computed accel and over-nulls a legitimate change."""
        self.conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, flags)"
            " VALUES ('aabbcc', 'SP-ABC', 'A319', 0)"
        )
        self.conn.commit()
        # Position 1 (t0): gs=400 — valid baseline, last_gs=400 at t0.
        self._write([{"hex": "aabbcc", "lat": 52.0, "lon": 21.0,
                       "seen_pos": 0, "gs": 400.0, "type": "mlat"}], self.now)
        self._poll(self.conn)
        # Position 2 (t+5): gs=800 nulled by the hard limit; last_gs stays 400 @ t0.
        self._write([{"hex": "aabbcc", "lat": 52.001, "lon": 21.001,
                       "seen_pos": 0, "gs": 800.0, "type": "mlat"}], self.now + 5)
        self._poll(self.conn)
        # Position 3 (t+10): gs=460. Real accel since the last valid gs (t0):
        # 60/10 = 6 kts/s < 8 → keep. The old mismatched window 60/5 = 12 > 8
        # would have wrongly nulled it.
        self._write([{"hex": "aabbcc", "lat": 52.002, "lon": 21.002,
                       "seen_pos": 0, "gs": 460.0, "type": "mlat"}], self.now + 10)
        self._poll(self.conn)
        assert self._gs_at("aabbcc") == pytest.approx(460.0)


# ---------------------------------------------------------------------------
# _update_flight_agg — aggregate column correctness
# ---------------------------------------------------------------------------

class TestUpdateFlightAgg:
    @pytest.fixture(autouse=True)
    def setup(self):
        _reset_collector_state()
        enrichment.clear_cache()
        self.conn = make_db()
        from readsbstats.collector import _open_flight
        # Open a flight with all aggregate fields NULL / zero
        self.fid = _open_flight(
            self.conn, "aabbcc", 1000, None, None, None,
            None, None, 52.0, 21.0, None, None, None, None,
        )
        self.conn.commit()
        yield
        self.conn.close()

    def _agg(self):
        return self.conn.execute(
            "SELECT * FROM flights WHERE id = ?", (self.fid,)
        ).fetchone()

    def _call(self, **kwargs):
        from readsbstats.collector import _update_flight_agg
        defaults = dict(
            conn=self.conn, flight_id=self.fid, icao="aabbcc",
            pos_ts=1001, callsign=None, registration=None, aircraft_type=None,
            squawk=None, lat=52.0, lon=21.0, alt=None, gs=None, rssi=None,
            source_type=None, distance_nm=None, distance_bearing=None,
        )
        defaults.update(kwargs)
        _update_flight_agg(**defaults)
        self.conn.commit()

    # --- position counters ---

    def test_total_positions_increments(self):
        self._call()
        assert self._agg()["total_positions"] == 1
        self._call(pos_ts=1002)
        assert self._agg()["total_positions"] == 2

    def test_adsb_positions_increments_for_adsb_source(self):
        self._call(source_type="adsb_icao")
        assert self._agg()["adsb_positions"] == 1
        assert self._agg()["mlat_positions"] == 0

    def test_mlat_positions_increments_for_mlat_source(self):
        self._call(source_type="mlat")
        assert self._agg()["mlat_positions"] == 1
        assert self._agg()["adsb_positions"] == 0

    def test_other_source_increments_neither_adsb_nor_mlat(self):
        self._call(source_type="mode_s")
        assert self._agg()["adsb_positions"] == 0
        assert self._agg()["mlat_positions"] == 0

    # --- max_alt_baro ---

    def test_max_alt_set_from_null(self):
        self._call(alt=35000)
        assert self._agg()["max_alt_baro"] == 35000

    def test_max_alt_updated_when_higher(self):
        self._call(alt=35000)
        self._call(pos_ts=1002, alt=36000)
        assert self._agg()["max_alt_baro"] == 36000

    def test_max_alt_not_updated_when_lower(self):
        self._call(alt=35000)
        self._call(pos_ts=1002, alt=30000)
        assert self._agg()["max_alt_baro"] == 35000

    def test_max_alt_not_updated_when_none(self):
        self._call(alt=35000)
        self._call(pos_ts=1002, alt=None)
        assert self._agg()["max_alt_baro"] == 35000

    # --- max_gs ---

    def test_max_gs_updated_when_higher(self):
        self._call(gs=400.0)
        self._call(pos_ts=1002, gs=500.0)
        assert self._agg()["max_gs"] == 500.0

    def test_max_gs_not_updated_when_lower(self):
        self._call(gs=500.0)
        self._call(pos_ts=1002, gs=400.0)
        assert self._agg()["max_gs"] == 500.0

    # --- min_rssi / max_rssi ---

    def test_min_rssi_updated_when_lower(self):
        self._call(rssi=-10.0)
        self._call(pos_ts=1002, rssi=-20.0)
        assert self._agg()["min_rssi"] == -20.0

    def test_min_rssi_not_updated_when_higher(self):
        self._call(rssi=-20.0)
        self._call(pos_ts=1002, rssi=-10.0)
        assert self._agg()["min_rssi"] == -20.0

    def test_max_rssi_updated_when_higher(self):
        self._call(rssi=-10.0)
        self._call(pos_ts=1002, rssi=-5.0)
        assert self._agg()["max_rssi"] == -5.0

    def test_max_rssi_not_updated_when_lower(self):
        self._call(rssi=-5.0)
        self._call(pos_ts=1002, rssi=-10.0)
        assert self._agg()["max_rssi"] == -5.0

    def test_min_and_max_rssi_independent(self):
        """Single update sets both min and max to the same value."""
        self._call(rssi=-15.0)
        assert self._agg()["min_rssi"] == -15.0
        assert self._agg()["max_rssi"] == -15.0

    # --- max_distance_nm ---

    def test_distance_updated_when_farther(self):
        self._call(distance_nm=100.0)
        self._call(pos_ts=1002, distance_nm=200.0)
        assert self._agg()["max_distance_nm"] == pytest.approx(200.0)

    def test_distance_not_updated_when_closer(self):
        self._call(distance_nm=200.0)
        self._call(pos_ts=1002, distance_nm=100.0)
        assert self._agg()["max_distance_nm"] == pytest.approx(200.0)

    # --- callsign / squawk write semantics ---

    def test_callsign_first_value_wins(self):
        """callsign uses COALESCE(existing, new) — first non-null sticks."""
        self._call(callsign="LOT123")
        self._call(pos_ts=1002, callsign="RYR456")
        assert self._agg()["callsign"] == "LOT123"

    def test_callsign_set_when_previously_null(self):
        self._call(callsign=None)
        self._call(pos_ts=1002, callsign="LOT123")
        assert self._agg()["callsign"] == "LOT123"

    def test_squawk_last_non_null_wins(self):
        """squawk uses COALESCE(new, existing) — latest non-null overwrites."""
        self._call(squawk="1234")
        self._call(pos_ts=1002, squawk="5678")
        assert self._agg()["squawk"] == "5678"

    def test_squawk_null_does_not_overwrite(self):
        self._call(squawk="1234")
        self._call(pos_ts=1002, squawk=None)
        assert self._agg()["squawk"] == "1234"

    # --- category (audit-12 #144) ---

    def test_category_set_when_previously_null(self):
        """Regression for audit-12 #144 — readsb often emits `category` only
        after the first position. _update_flight_agg must carry it forward,
        not leave the column NULL forever."""
        self._call(category=None)
        self._call(pos_ts=1002, category="A3")
        assert self._agg()["category"] == "A3"

    def test_category_first_value_wins(self):
        """COALESCE(existing, new) — first non-null sticks (same semantics
        as callsign/registration/aircraft_type)."""
        self._call(category="A3")
        self._call(pos_ts=1002, category="A5")
        assert self._agg()["category"] == "A3"

    def test_category_null_does_not_clear(self):
        self._call(category="A3")
        self._call(pos_ts=1002, category=None)
        assert self._agg()["category"] == "A3"

    # --- last_seen ---

    def test_last_seen_advances(self):
        self._call(pos_ts=2000)
        assert self._agg()["last_seen"] == 2000

    def test_last_seen_does_not_go_backwards(self):
        self._call(pos_ts=2000)
        self._call(pos_ts=1500)  # older timestamp
        assert self._agg()["last_seen"] == 2000

    # --- bounding box ---

    def test_lat_lon_bounds_expand(self):
        self._call(lat=52.0, lon=21.0)
        self._call(pos_ts=1002, lat=53.0, lon=22.0)
        row = self._agg()
        assert row["lat_min"] == pytest.approx(52.0)
        assert row["lat_max"] == pytest.approx(53.0)
        assert row["lon_min"] == pytest.approx(21.0)
        assert row["lon_max"] == pytest.approx(22.0)

    def test_lat_lon_bounds_do_not_shrink(self):
        self._call(lat=51.0, lon=20.0)
        self._call(pos_ts=1002, lat=52.0, lon=21.0)
        self._call(pos_ts=1003, lat=51.5, lon=20.5)  # inside existing bounds
        row = self._agg()
        assert row["lat_min"] == pytest.approx(51.0)
        assert row["lat_max"] == pytest.approx(52.0)

    # --- _active state ---

    def test_active_last_seen_updated(self):
        from readsbstats.collector import _active
        self._call(pos_ts=9999)
        assert _active["aabbcc"]["last_seen"] == 9999


# ---------------------------------------------------------------------------
# _purge
# ---------------------------------------------------------------------------

class TestPurge:
    @pytest.fixture(autouse=True)
    def setup(self):
        _reset_collector_state()
        self.conn = make_db()
        # Purge is gated on rollup-backfill completion; these tests exercise
        # the post-backfill behavior (the gate itself is covered by
        # TestPurgeGatedOnRollupReadiness).
        self.conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('rollups_ready', '1')")
        self.conn.commit()
        yield
        self.conn.close()

    def _insert_flight(self, first_seen, last_seen, total_pos=10):
        cur = self.conn.execute(
            """INSERT INTO flights
               (icao_hex, first_seen, last_seen, total_positions,
                adsb_positions, mlat_positions, lat_min, lat_max, lon_min, lon_max)
               VALUES ('aabbcc',?,?,?,0,0,0,0,0,0)""",
            (first_seen, last_seen, total_pos),
        )
        self.conn.commit()
        return cur.lastrowid

    def _insert_position(self, flight_id, ts):
        insert_position(self.conn, flight_id, ts, lat=52.0, lon=21.0)
        self.conn.commit()

    def _insert_pos_full(self, flight_id, ts, *, lat, lon, gs, st):
        insert_position(self.conn, flight_id, ts, lat=lat, lon=lon, gs=gs,
                        source_type=st)
        self.conn.commit()

    def test_crossing_flight_aggregates_recomputed(self, monkeypatch):
        """Audit 17: a flight straddling the retention cutoff keeps some
        positions and loses others, so every position-derived aggregate must be
        recomputed from the SURVIVORS — not left at the pre-purge stale value.
        This is the only Python-side aggregate-correction path."""
        from readsbstats import config as _config, geo
        monkeypatch.setattr("readsbstats.config.RETENTION_DAYS", 1)
        monkeypatch.setattr("readsbstats.config.MIN_POSITIONS_KEEP", 2)
        cutoff = int(time.time()) - 86400
        rlat, rlon = _config.RECEIVER_LAT, _config.RECEIVER_LON
        fid = self._insert_flight(cutoff - 100, cutoff + 500, total_pos=3)
        # Seed STALE aggregates reflecting the soon-to-be-deleted far/fast pos.
        self.conn.execute(
            "UPDATE flights SET max_gs=999, max_distance_nm=9999, "
            "max_distance_bearing=123, primary_source='mlat' WHERE id=?", (fid,))
        self.conn.commit()
        # Deleted (before cutoff): far + very fast + MLAT.
        self._insert_pos_full(fid, cutoff - 50, lat=rlat + 5.0, lon=rlon + 5.0,
                              gs=999, st="mlat")
        # Survivors (>= cutoff): nearer + slower + ADS-B.
        self._insert_pos_full(fid, cutoff + 100, lat=rlat + 0.5, lon=rlon,
                              gs=400, st="adsb_icao")
        self._insert_pos_full(fid, cutoff + 200, lat=rlat + 1.0, lon=rlon,
                              gs=450, st="adsb_icao")
        from readsbstats.collector import _purge
        _purge(self.conn)
        row = self.conn.execute(
            "SELECT total_positions, max_gs, max_distance_nm, primary_source "
            "FROM flights WHERE id=?", (fid,)).fetchone()
        assert row["total_positions"] == 2
        assert row["max_gs"] == 450
        # Survivors are all ADS-B → no longer 'mlat'.
        assert row["primary_source"] != "mlat"
        # Distance reflects the farther SURVIVING point, not the deleted one.
        expected = geo.haversine_nm(rlat, rlon, rlat + 1.0, rlon)
        assert row["max_distance_nm"] == pytest.approx(expected, rel=1e-6)
        assert row["max_distance_nm"] < 9999

    def test_crossing_flight_rssi_range_recomputed_from_survivors(self, monkeypatch):
        """min_rssi / max_rssi must reflect only the positions that survive
        the purge (rssi is stored x10 via posenc; the stale values came from
        the deleted fix)."""
        monkeypatch.setattr("readsbstats.config.RETENTION_DAYS", 1)
        monkeypatch.setattr("readsbstats.config.MIN_POSITIONS_KEEP", 2)
        cutoff = int(time.time()) - 86400
        fid = self._insert_flight(cutoff - 100, cutoff + 500, total_pos=3)
        self.conn.execute(
            "UPDATE flights SET min_rssi=-49.5, max_rssi=-1.0 WHERE id=?", (fid,))
        self.conn.commit()
        # Deleted: carries the stale extremes.
        insert_position(self.conn, fid, cutoff - 50, lat=52.0, lon=21.0, rssi=-49.5)
        insert_position(self.conn, fid, cutoff - 40, lat=52.0, lon=21.0, rssi=-1.0)
        # Survivors, plus one without RSSI (must be ignored, not treated as 0).
        insert_position(self.conn, fid, cutoff + 100, lat=52.0, lon=21.0, rssi=-20.5)
        insert_position(self.conn, fid, cutoff + 200, lat=52.0, lon=21.0, rssi=-8.5)
        insert_position(self.conn, fid, cutoff + 300, lat=52.0, lon=21.0)
        self.conn.commit()
        from readsbstats.collector import _purge
        _purge(self.conn)
        row = self.conn.execute(
            "SELECT total_positions, min_rssi, max_rssi FROM flights WHERE id=?",
            (fid,)).fetchone()
        assert row["total_positions"] == 3
        assert row["min_rssi"] == pytest.approx(-20.5)
        assert row["max_rssi"] == pytest.approx(-8.5)

    def test_crossing_flight_with_all_positions_purged_is_zeroed_then_dropped(
            self, monkeypatch):
        """A flight spanning the cutoff whose positions are ALL older than the
        cutoff ends with total_positions == 0 (not the stale count). It is kept
        while last_seen >= cutoff (step 4 only drops fully-expired flights) and
        dropped by the purge that runs once its last_seen falls behind it."""
        monkeypatch.setattr("readsbstats.config.RETENTION_DAYS", 1)
        monkeypatch.setattr("readsbstats.config.MIN_POSITIONS_KEEP", 2)
        cutoff = int(time.time()) - 86400
        fid = self._insert_flight(cutoff - 100, cutoff + 500, total_pos=7)
        self._insert_position(fid, cutoff - 90)
        self._insert_position(fid, cutoff - 80)
        from readsbstats.collector import _purge
        _purge(self.conn)
        assert self.conn.execute(
            "SELECT COUNT(*) FROM positions WHERE flight_id=?", (fid,)
        ).fetchone()[0] == 0
        row = self.conn.execute(
            "SELECT total_positions FROM flights WHERE id=?", (fid,)).fetchone()
        assert row is not None and row["total_positions"] == 0

        # Time passes: last_seen is now behind the cutoff -> step 4 removes it.
        self.conn.execute(
            "UPDATE flights SET last_seen = ? WHERE id = ?", (cutoff - 10, fid))
        self.conn.commit()
        _purge(self.conn)
        assert self.conn.execute(
            "SELECT 1 FROM flights WHERE id=?", (fid,)).fetchone() is None

    def test_retention_zero_skips_purge(self, monkeypatch):
        monkeypatch.setattr("readsbstats.config.RETENTION_DAYS", 0)
        fid = self._insert_flight(1, 2, total_pos=1)
        self._insert_position(fid, 1)
        from readsbstats.collector import _purge
        _purge(self.conn)
        assert self.conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0] == 1

    def test_old_positions_deleted(self, monkeypatch):
        monkeypatch.setattr("readsbstats.config.RETENTION_DAYS", 1)
        cutoff = int(time.time()) - 86400
        fid = self._insert_flight(cutoff - 100, cutoff - 50)
        self._insert_position(fid, cutoff - 200)  # older than cutoff → deleted
        self._insert_position(fid, cutoff + 200)  # newer than cutoff → kept
        self._insert_position(fid, cutoff + 300)  # newer than cutoff → kept (need ≥ MIN=2 to survive)
        from readsbstats.collector import _purge
        _purge(self.conn)
        remaining = self.conn.execute(
            "SELECT COUNT(*) FROM positions WHERE flight_id = ?", (fid,)
        ).fetchone()[0]
        assert remaining == 2

    def test_stub_flight_deleted(self, monkeypatch):
        """Flight with total_positions < MIN_POSITIONS_KEEP and old last_seen → deleted."""
        monkeypatch.setattr("readsbstats.config.RETENTION_DAYS", 1)
        monkeypatch.setattr("readsbstats.config.MIN_POSITIONS_KEEP", 2)
        cutoff = int(time.time()) - 86400
        fid = self._insert_flight(cutoff - 200, cutoff - 100, total_pos=1)
        from readsbstats.collector import _purge
        _purge(self.conn)
        assert self.conn.execute(
            "SELECT COUNT(*) FROM flights WHERE id = ?", (fid,)
        ).fetchone()[0] == 0

    def test_recent_flight_not_deleted(self, monkeypatch):
        """Flight whose last_seen is within retention window must survive."""
        monkeypatch.setattr("readsbstats.config.RETENTION_DAYS", 1)
        now = int(time.time())
        fid = self._insert_flight(now - 3600, now - 60, total_pos=1)
        from readsbstats.collector import _purge
        _purge(self.conn)
        assert self.conn.execute(
            "SELECT COUNT(*) FROM flights WHERE id = ?", (fid,)
        ).fetchone()[0] == 1

    def test_active_flight_not_deleted(self, monkeypatch):
        """A flight listed in active_flights must never be purged."""
        monkeypatch.setattr("readsbstats.config.RETENTION_DAYS", 1)
        cutoff = int(time.time()) - 86400
        fid = self._insert_flight(cutoff - 200, cutoff - 100, total_pos=1)
        self.conn.execute(
            "INSERT INTO active_flights VALUES ('aabbcc', ?, ?)", (fid, cutoff - 100)
        )
        self.conn.commit()
        from readsbstats.collector import _purge
        _purge(self.conn)
        assert self.conn.execute(
            "SELECT COUNT(*) FROM flights WHERE id = ?", (fid,)
        ).fetchone()[0] == 1

    def test_zombie_flight_deleted_when_all_positions_purged(self, monkeypatch):
        """A flight whose ALL positions age out must not survive as a zombie.

        Bug: the old order was DELETE positions → DELETE flights (using stale count)
        → UPDATE recount.  A flight with total_positions >= MIN survived the DELETE
        (stale count was fine), then got its count zeroed by the UPDATE, leaving a
        row with total_positions=0 and no position rows — a zombie that persists
        until the next purge cycle.
        """
        monkeypatch.setattr("readsbstats.config.RETENTION_DAYS", 1)
        monkeypatch.setattr("readsbstats.config.MIN_POSITIONS_KEEP", 2)
        cutoff = int(time.time()) - 86400
        # Flight well above MIN but ALL positions are old
        fid = self._insert_flight(cutoff - 300, cutoff - 100, total_pos=5)
        for i in range(5):
            self._insert_position(fid, cutoff - 300 + i)  # all before cutoff
        from readsbstats.collector import _purge
        _purge(self.conn)
        assert self.conn.execute(
            "SELECT COUNT(*) FROM flights WHERE id = ?", (fid,)
        ).fetchone()[0] == 0, "flight with all-purged positions should be deleted, not left as zombie"

    def test_total_positions_recounted_after_purge(self, monkeypatch):
        """After positions are purged, total_positions is recomputed from surviving rows."""
        monkeypatch.setattr("readsbstats.config.RETENTION_DAYS", 1)
        cutoff = int(time.time()) - 86400
        fid = self._insert_flight(cutoff - 200, cutoff - 50, total_pos=3)
        self._insert_position(fid, cutoff - 300)  # old → deleted
        self._insert_position(fid, cutoff + 100)  # recent → kept
        self._insert_position(fid, cutoff + 200)  # recent → kept
        from readsbstats.collector import _purge
        _purge(self.conn)
        row = self.conn.execute(
            "SELECT total_positions FROM flights WHERE id = ?", (fid,)
        ).fetchone()
        assert row["total_positions"] == 2

    # BE-7 (Audit 2026-05-31): a flight that crosses the cutoff (started before,
    # still seen after) keeps some positions and loses others. ALL its
    # position-derived aggregates must be recomputed from the surviving rows —
    # not just total_positions.

    def _insert_rich_position(self, flight_id, ts, lat, lon, gs, alt, source_type):
        insert_position(self.conn, flight_id, ts, lat=lat, lon=lon, gs=gs,
                        alt_baro=alt, source_type=source_type)
        self.conn.commit()

    def test_crossing_flight_aggregates_recomputed_rich_positions(self, monkeypatch):
        from readsbstats import geo
        from readsbstats.collector import _purge
        monkeypatch.setattr("readsbstats.config.RETENTION_DAYS", 1)
        monkeypatch.setattr("readsbstats.config.MIN_POSITIONS_KEEP", 2)
        cutoff = int(time.time()) - 86400

        # Stale aggregates reflect the full pre-purge set (incl. the far/fast/high
        # old positions). After purge they must reflect only the remaining rows.
        cur = self.conn.execute(
            """INSERT INTO flights
               (icao_hex, first_seen, last_seen, total_positions,
                adsb_positions, mlat_positions, max_gs, max_alt_baro,
                lat_min, lat_max, lon_min, lon_max,
                max_distance_nm, max_distance_bearing, primary_source)
               VALUES ('aabbcc',?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (cutoff - 500, cutoff + 500, 5, 2, 2, 900.0, 50000,
             10.0, 53.0, 10.0, 22.0, 9999.0, 12.0, "adsb"),
        )
        fid = cur.lastrowid
        self.conn.commit()

        # Old positions (ts < cutoff): far away, fast, high — all deleted.
        self._insert_rich_position(fid, cutoff - 400, 10.0, 10.0, 900.0, 50000, "adsb_icao")
        self._insert_rich_position(fid, cutoff - 300, 11.0, 11.0, 800.0, 49000, "mlat")
        # Surviving positions (ts >= cutoff): near the receiver, slower, lower.
        survivors = [
            (cutoff + 100, 52.0, 21.0, 400.0, 30000, "adsb_icao"),
            (cutoff + 200, 52.5, 21.5, 450.0, 31000, "adsb_icao"),
            (cutoff + 300, 53.0, 22.0, 420.0, 30500, "mlat"),
        ]
        for ts, lat, lon, gs, alt, st in survivors:
            self._insert_rich_position(fid, ts, lat, lon, gs, alt, st)

        _purge(self.conn)

        row = self.conn.execute(
            """SELECT total_positions, adsb_positions, mlat_positions,
                      max_gs, max_alt_baro, lat_min, lat_max, lon_min, lon_max,
                      max_distance_nm, max_distance_bearing, primary_source
               FROM flights WHERE id = ?""", (fid,),
        ).fetchone()
        assert row is not None, "crossing flight must survive the purge"
        assert row["total_positions"] == 3
        assert row["adsb_positions"] == 2
        assert row["mlat_positions"] == 1
        assert row["max_gs"] == 450.0          # not the deleted 900
        assert row["max_alt_baro"] == 31000    # not the deleted 50000
        assert row["lat_min"] == 52.0 and row["lat_max"] == 53.0  # not 10/53
        assert row["lon_min"] == 21.0 and row["lon_max"] == 22.0
        # adsb 2/3 < 0.8, mlat 1/3 < 0.8, (adsb+mlat)/3 == 1.0 >= 0.5 → "mixed"
        assert row["primary_source"] == "mixed"

        # max_distance/bearing recomputed over surviving rows only (receiver-relative).
        expected = max(
            geo.haversine_nm(config.RECEIVER_LAT, config.RECEIVER_LON, lat, lon)
            for _, lat, lon, *_ in survivors
        )
        assert row["max_distance_nm"] == pytest.approx(expected, abs=0.01)
        assert row["max_distance_nm"] < 9999.0  # the stale far value is gone

    def test_active_crossing_flight_aggregates_preserved(self, monkeypatch):
        """An open (active) flight that crosses the cutoff must NOT have its
        aggregates recomputed by purge. The collector owns an active flight's
        running aggregates in memory and rewrites them on close; a purge-time
        recompute would momentarily clobber them from a partial position set.
        Steps 3/4 already exclude active flights; step 2 must match."""
        from readsbstats.collector import _purge
        monkeypatch.setattr("readsbstats.config.RETENTION_DAYS", 1)
        monkeypatch.setattr("readsbstats.config.MIN_POSITIONS_KEEP", 2)
        cutoff = int(time.time()) - 86400

        cur = self.conn.execute(
            """INSERT INTO flights
               (icao_hex, first_seen, last_seen, total_positions,
                adsb_positions, mlat_positions, max_gs, max_alt_baro,
                lat_min, lat_max, lon_min, lon_max,
                max_distance_nm, max_distance_bearing, primary_source)
               VALUES ('aabbcc',?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (cutoff - 500, cutoff + 500, 5, 2, 2, 900.0, 50000,
             10.0, 53.0, 10.0, 22.0, 9999.0, 12.0, "adsb"),
        )
        fid = cur.lastrowid
        self.conn.execute(
            "INSERT INTO active_flights VALUES ('aabbcc', ?, ?)", (fid, cutoff + 500)
        )
        self.conn.commit()

        # Old positions deleted; survivors near the receiver — a recompute
        # would shrink max_gs/max_alt/distance away from the stale values.
        self._insert_rich_position(fid, cutoff - 400, 10.0, 10.0, 900.0, 50000, "adsb_icao")
        for ts, lat, lon, gs, alt, st in [
            (cutoff + 100, 52.0, 21.0, 400.0, 30000, "adsb_icao"),
            (cutoff + 200, 52.5, 21.5, 450.0, 31000, "mlat"),
        ]:
            self._insert_rich_position(fid, ts, lat, lon, gs, alt, st)

        _purge(self.conn)

        row = self.conn.execute(
            """SELECT max_gs, max_alt_baro, lat_min, lat_max,
                      max_distance_nm, max_distance_bearing
               FROM flights WHERE id = ?""", (fid,),
        ).fetchone()
        assert row is not None, "active crossing flight must survive the purge"
        # Aggregates untouched — still the collector-owned stale values.
        assert row["max_gs"] == 900.0
        assert row["max_alt_baro"] == 50000
        assert row["lat_min"] == 10.0 and row["lat_max"] == 53.0
        assert row["max_distance_nm"] == 9999.0
        assert row["max_distance_bearing"] == 12.0


# ---------------------------------------------------------------------------
# Batched positions purge
# ---------------------------------------------------------------------------

class TestBatchedPositionsPurge:
    @pytest.fixture(autouse=True)
    def setup(self):
        _reset_collector_state()
        self.conn = make_db()
        # Purge is gated on rollup-backfill completion; this test exercises
        # the post-backfill batching behavior.
        self.conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('rollups_ready', '1')")
        self.conn.commit()
        yield
        self.conn.close()

    def test_purge_deletes_in_batches_with_commit_each(self, monkeypatch):
        from readsbstats import collector
        sleeps = []
        monkeypatch.setattr(collector.time, "sleep", sleeps.append)
        conn = self.conn
        wrapped = CountingConn(conn)
        monkeypatch.setattr(collector.config, "RETENTION_DAYS", 1)
        monkeypatch.setattr(collector, "_PURGE_BATCH", 2)
        conn.execute(
            "INSERT INTO flights (icao_hex, first_seen, last_seen, total_positions) "
            "VALUES ('abc123', 1, 5, 5)")
        fid = conn.execute("SELECT id FROM flights").fetchone()[0]
        for ts in range(1, 6):     # 5 ancient positions → 3 batches at size 2
            insert_position(conn, fid, ts)
        conn.commit()
        commits_before = wrapped.commits
        deletes = []
        # Trace on the raw connection (the wrapper forwards execute() to it).
        conn.set_trace_callback(
            lambda stmt: deletes.append(stmt)
            if stmt.lstrip().startswith("DELETE FROM positions") else None)
        try:
            collector._purge(wrapped)
        finally:
            conn.set_trace_callback(None)
        assert conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0] == 0
        # Exactly three batched DELETEs (2+2+1): a single unbatched DELETE
        # would be followed by one empty one (2 statements), not three.
        assert len(deletes) == 3
        # One pause between full batches; none after the short final batch.
        assert sleeps == [0.2, 0.2]
        # ≥3 `with conn:` commits for the position batches alone (2+2+1)
        assert wrapped.commits - commits_before >= 3


# ---------------------------------------------------------------------------
# Purge gated on rollup readiness
# ---------------------------------------------------------------------------

class TestPurgeGatedOnRollupReadiness:
    """Retention purge must wait for the one-time rollup backfill: deleting
    raw rows whose days aren't in grid_daily/coverage_daily yet would
    permanently lose all-time heatmap/coverage history for those days."""

    @pytest.fixture(autouse=True)
    def setup(self):
        _reset_collector_state()
        self.conn = make_db()
        yield
        self.conn.close()

    def test_purge_noop_until_rollups_ready_then_deletes(self, monkeypatch):
        from readsbstats import collector
        monkeypatch.setattr(collector.time, "sleep", lambda s: None)
        monkeypatch.setattr(collector.config, "RETENTION_DAYS", 1)
        self.conn.execute(
            "INSERT INTO flights (icao_hex, first_seen, last_seen, total_positions) "
            "VALUES ('abc123', 1, 5, 3)")
        fid = self.conn.execute("SELECT id FROM flights").fetchone()[0]
        for ts in (1, 2, 3):   # ancient — far beyond any retention cutoff
            insert_position(self.conn, fid, ts, lat=52.0, lon=21.0)
        self.conn.commit()

        # Backfill not finished (no rollups_ready flag) → nothing is deleted.
        collector._purge(self.conn)
        assert self.conn.execute(
            "SELECT COUNT(*) FROM positions").fetchone()[0] == 3

        # Flag set (backfill complete) → the same purge now deletes.
        self.conn.execute(
            "INSERT INTO meta(key, value) VALUES('rollups_ready', '1')")
        self.conn.commit()
        collector._purge(self.conn)
        assert self.conn.execute(
            "SELECT COUNT(*) FROM positions").fetchone()[0] == 0


# ---------------------------------------------------------------------------
# _run_maintenance
# ---------------------------------------------------------------------------

class TestRunMaintenance:
    @pytest.fixture(autouse=True)
    def setup(self):
        _reset_collector_state()
        self.conn = make_db()
        yield
        self.conn.close()

    def test_run_maintenance_executes_without_error(self):
        """_run_maintenance wraps _purge + PRAGMA optimize; must be a no-op
        safe call on a fresh DB with retention disabled."""
        from readsbstats import collector
        collector._run_maintenance(self.conn)   # must not raise

    def test_run_maintenance_prunes_the_fine_grid(self):
        """Nothing else removes old 0.01-degree cells: without this call
        grid_daily grows for ever."""
        from readsbstats import collector
        old = int(time.time()) // 86400 - config.GRID_FINE_RETENTION_DAYS - 1
        self.conn.execute(
            "INSERT INTO grid_daily (scale, day, lat_b, lon_b, w) VALUES (100, ?, 1, 1, 1)", (old,))
        self.conn.commit()
        collector._run_maintenance(self.conn)
        assert self.conn.execute("SELECT COUNT(*) FROM grid_daily").fetchone()[0] == 0
        assert not self.conn.in_transaction


# ---------------------------------------------------------------------------
# _poll edge cases — ground altitude and emergency squawks
# ---------------------------------------------------------------------------

class TestPollEdgeCases:
    @pytest.fixture(autouse=True)
    def setup(self, monkeypatch, tmp_path):
        _reset_collector_state()
        enrichment.clear_cache()
        self.conn = make_db()

        self.json_path = tmp_path / "aircraft.json"
        monkeypatch.setattr("readsbstats.config.AIRCRAFT_JSON", str(self.json_path))
        monkeypatch.setattr("readsbstats.collector.config", config)

        # Enable Telegram for notification tests
        monkeypatch.setattr(config, "TELEGRAM_TOKEN", "tok")
        monkeypatch.setattr(config, "TELEGRAM_CHAT_ID", "123")

        # Track notifier calls
        from readsbstats import notifier
        self.squawk_calls = []
        monkeypatch.setattr(notifier, "notify_military",    lambda *a: None)
        monkeypatch.setattr(notifier, "notify_interesting", lambda *a: None)
        monkeypatch.setattr(notifier, "notify_squawk",
                            lambda *a: self.squawk_calls.append(a))

        yield
        # Dispatch this test's own alerts while its notifier patches are still
        # active (this teardown runs before monkeypatch undoes them), so none
        # spill into the next test.
        from readsbstats import collector
        collector._drain_notifications(timeout=5.0)
        self.conn.close()

    def _write_json(self, aircraft, now=None):
        self.json_path.write_text(
            json.dumps({"now": now or time.time(), "aircraft": aircraft})
        )

    def test_ground_altitude_stored_as_zero(self):
        """alt_baro == 'ground' must be stored as integer 0, not NULL."""
        from readsbstats.collector import _poll
        self._write_json([
            {"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0,
             "alt_baro": "ground"},
        ])
        _poll(self.conn)
        row = self.conn.execute("SELECT alt_baro FROM positions").fetchone()
        assert row is not None
        assert row["alt_baro"] == 0

    def test_at_sign_callsign_treated_as_null(self):
        """Mode S null-padded callsigns like '@@@@@@@@' must be treated as None."""
        from readsbstats.collector import _poll
        self._write_json([
            {"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0,
             "flight": "@@@@@@@@"},
        ])
        _poll(self.conn)
        row = self.conn.execute("SELECT callsign FROM flights").fetchone()
        assert row["callsign"] is None

    def test_partial_at_sign_callsign_treated_as_null(self):
        """Callsigns with any @ character are garbage and must be treated as None."""
        from readsbstats.collector import _poll
        self._write_json([
            {"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0,
             "flight": "LOT@@@@@"},
        ])
        _poll(self.conn)
        row = self.conn.execute("SELECT callsign FROM flights").fetchone()
        assert row["callsign"] is None

    def test_missing_alt_baro_stored_as_null(self):
        from readsbstats.collector import _poll
        self._write_json([
            {"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0},
        ])
        _poll(self.conn)
        row = self.conn.execute("SELECT alt_baro FROM positions").fetchone()
        assert row["alt_baro"] is None

    def test_emergency_squawk_triggers_notification(self):
        from readsbstats import collector
        from readsbstats.collector import _poll
        self._write_json([
            {"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0,
             "squawk": "7700"},
        ])
        _poll(self.conn)
        collector._drain_notifications(timeout=1.0)
        assert len(self.squawk_calls) == 1
        assert self.squawk_calls[0][3] == "7700"  # squawk value in args

    def test_emergency_squawk_not_repeated_same_flight(self):
        """Same flight_id with the same emergency squawk must only notify once."""
        from readsbstats import collector
        from readsbstats.collector import _poll
        now = time.time()
        self._write_json([
            {"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0,
             "squawk": "7700"},
        ], now)
        _poll(self.conn)

        # Second poll, same flight, same squawk
        self.json_path.write_text(json.dumps({
            "now": now + 10,
            "aircraft": [{"hex": "aabbcc", "lat": 52.1, "lon": 21.1,
                          "seen_pos": 0, "squawk": "7700"}],
        }))
        _poll(self.conn)

        collector._drain_notifications(timeout=1.0)
        assert len(self.squawk_calls) == 1  # still only one notification

    def test_all_three_emergency_squawks_trigger(self):
        from readsbstats import collector
        from readsbstats.collector import _poll
        for i, sqk in enumerate(["7500", "7600", "7700"]):
            _reset_collector_state()
            enrichment.clear_cache()
            conn = make_db()
            self.json_path.write_text(json.dumps({
                "now": time.time(),
                "aircraft": [{"hex": f"aa00{i:02d}", "lat": 52.0, "lon": 21.0,
                               "seen_pos": 0, "squawk": sqk}],
            }))
            _poll(conn)
            conn.close()
            # Wait for this poll's alert before the next iteration: the reset
            # above flushes the notification queue, so an alert still queued
            # would be dropped and the count would come up short.
            collector._drain_notifications(timeout=5.0)
            assert len(self.squawk_calls) == i + 1
        assert [c[3] for c in self.squawk_calls] == ["7500", "7600", "7700"]

    def test_non_emergency_squawk_does_not_notify(self):
        from readsbstats.collector import _poll
        self._write_json([
            {"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0,
             "squawk": "1234"},
        ])
        _poll(self.conn)
        assert len(self.squawk_calls) == 0

    def test_squawk_added_to_squawk_notified_set(self):
        from readsbstats.collector import _poll, _squawk_notified
        self._write_json([
            {"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0,
             "squawk": "7600"},
        ])
        _poll(self.conn)
        fid = self.conn.execute("SELECT id FROM flights").fetchone()[0]
        assert fid in _squawk_notified

    def test_ghost_position_with_emergency_squawk_does_not_notify(self, monkeypatch):
        """Audit 2026-05-25: notifications used to be queued and dedupe sets
        mutated BEFORE the ghost-position filter. A bad ADS-B jump carrying a
        7x00 squawk produced an emergency alert for a position the collector
        then rejected, and the flight_id was added to `_squawk_notified` so
        later legitimate emergencies on the same flight were suppressed."""
        from readsbstats import collector, config as cfg
        from readsbstats.collector import _poll, _squawk_notified
        monkeypatch.setattr(cfg, "MAX_SPEED_KTS", 1500)
        now = time.time()

        # First sample: real flight, no emergency squawk.
        self._write_json([
            {"hex": "aabbcc", "lat": 52.6, "lon": 20.75, "seen_pos": 0,
             "type": "mlat"},
        ], now)
        _poll(self.conn)
        fid = self.conn.execute(
            "SELECT id FROM flights WHERE icao_hex='aabbcc'"
        ).fetchone()[0]

        # Second sample 5 s later: ghost (~323 000 kts implied) AND squawk 7700.
        self.json_path.write_text(json.dumps({
            "now": now + 5,
            "aircraft": [
                {"hex": "aabbcc", "lat": 59.7, "lon": 21.5, "seen_pos": 0,
                 "type": "adsb_icao", "squawk": "7700"},
            ],
        }))
        _poll(self.conn)
        collector._drain_notifications(timeout=1.0)

        # Position must not have been recorded.
        total = self.conn.execute(
            "SELECT total_positions FROM flights WHERE id=?", (fid,)
        ).fetchone()["total_positions"]
        assert total == 1
        # No emergency notification must have been queued or sent.
        assert self.squawk_calls == []
        # The flight_id must not be locked out of future legitimate alerts.
        assert fid not in _squawk_notified

    def test_squawk_notified_dropped_on_close_flight(self):
        """Audit-12 #186 — `_squawk_notified` historically grew unboundedly:
        every emergency-squawk flight_id was kept forever. Now the flight_id
        is dropped from the set when `_close_flight` finalises, so the set
        is naturally bounded by max-concurrent-active-flights."""
        from readsbstats.collector import _close_flight, _squawk_notified
        # Set up a flight + put its id in the squawk-notified set
        cur = self.conn.execute(
            "INSERT INTO flights (icao_hex, first_seen, last_seen, total_positions) "
            "VALUES ('aabbcc', 1000, 2000, 10)"
        )
        fid = cur.lastrowid
        self.conn.execute(
            "INSERT INTO active_flights (icao_hex, flight_id, last_seen) VALUES ('aabbcc', ?, 2000)",
            (fid,),
        )
        self.conn.commit()
        # Re-seed in-memory state to match
        from readsbstats import collector as _c
        _c._active["aabbcc"] = {"flight_id": fid, "last_seen": 2000, "last_pos_ts": 2000}
        _squawk_notified.add(fid)

        _close_flight(self.conn, "aabbcc")

        assert fid not in _squawk_notified, (
            "flight_id was not dropped from _squawk_notified on _close_flight"
        )

    def test_empty_hex_entry_skipped(self):
        """Aircraft with empty hex string must not create a flight."""
        from readsbstats.collector import _poll
        self._write_json([
            {"hex": "", "lat": 52.0, "lon": 21.0, "seen_pos": 0},
            {"hex": "~", "lat": 52.0, "lon": 21.0, "seen_pos": 0},  # ~ only → empty after strip
        ])
        _poll(self.conn)
        assert self.conn.execute("SELECT COUNT(*) FROM flights").fetchone()[0] == 0

    def test_duplicate_pos_ts_skipped(self):
        """A position with the same ts as last_pos_ts must be ignored."""
        from readsbstats.collector import _poll
        now = time.time()
        self._write_json([{"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0}], now)
        _poll(self.conn)
        pos_count_after_first = self.conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0]

        # Second file with identical now and seen_pos=0 → same pos_ts
        self.json_path.write_text(
            json.dumps({"now": now + 0.001, "aircraft": [
                {"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0.001}
            ]})
        )
        _poll(self.conn)
        # pos_ts is truncated to int; if same integer, should be skipped
        pos_count_after_second = self.conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0]
        assert pos_count_after_second == pos_count_after_first

    def test_military_first_sighting_queues_notification(self, monkeypatch):
        """First new flight for a military ICAO must call notify_military."""
        from readsbstats import collector, notifier
        mil_calls = []
        monkeypatch.setattr(notifier, "notify_military", lambda *a: mil_calls.append(a))

        # Insert a military aircraft in aircraft_db
        self.conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, flags) "
            "VALUES ('aabbcc', 'MIL-1', 'C130', 1)"
        )
        self.conn.commit()

        from readsbstats.collector import _poll
        self._write_json([{"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0}])
        _poll(self.conn)
        collector._drain_notifications(timeout=2.0)
        assert len(mil_calls) == 1

    def test_military_second_sighting_no_repeat_notification(self, monkeypatch):
        """Subsequent flights for the same military ICAO must not re-notify."""
        from readsbstats import collector, config, notifier
        mil_calls = []
        monkeypatch.setattr(notifier, "notify_military", lambda *a: mil_calls.append(a))

        self.conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, flags) "
            "VALUES ('aabbcc', 'MIL-1', 'C130', 1)"
        )
        self.conn.commit()

        from readsbstats.collector import _poll, _active
        now = time.time()
        gap = config.FLIGHT_GAP_SEC + 60

        # First flight
        self._write_json([{"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0}], now)
        _poll(self.conn)
        collector._drain_notifications(timeout=2.0)
        fid = _active["aabbcc"]["flight_id"]
        self.conn.execute("UPDATE flights SET total_positions=5 WHERE id=?", (fid,))
        self.conn.commit()

        # Gap → second flight (no pending notifications expected, thread not updated)
        self.json_path.write_text(json.dumps({
            "now": now + gap,
            "aircraft": [{"hex": "aabbcc", "lat": 52.5, "lon": 21.5, "seen_pos": 0}],
        }))
        _poll(self.conn)
        # Second flight for already-notified ICAO → no new thread, join existing (already done)
        if collector._consumer_thread and collector._consumer_thread.is_alive():
            collector._drain_notifications(timeout=2.0)
        assert len(mil_calls) == 1  # still only one notification

    def test_interesting_first_sighting_queues_notification(self, monkeypatch):
        """First new flight for an interesting ICAO must call notify_interesting."""
        from readsbstats import collector, notifier
        int_calls = []
        monkeypatch.setattr(notifier, "notify_interesting", lambda *a: int_calls.append(a))

        self.conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, flags) "
            "VALUES ('aabbcc', 'INT-1', 'B734', 2)"  # flags=2 = interesting
        )
        self.conn.commit()

        from readsbstats.collector import _poll
        self._write_json([{"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0}])
        _poll(self.conn)
        collector._drain_notifications(timeout=2.0)
        assert len(int_calls) == 1

    def test_out_of_order_position_is_dropped(self):
        """A fix older than the flight's last_pos_ts must not be inserted
        (strict `<`; the equal-ts case is covered by the ghost filter)."""
        from readsbstats.collector import _poll, _active
        now = int(time.time())
        self._write_json(
            [{"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0}], now)
        _poll(self.conn)
        assert _active["aabbcc"]["last_pos_ts"] == now
        assert self.conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0] == 1

        # Stale replay: same aircraft, position timestamped 30 s earlier.
        self._write_json(
            [{"hex": "aabbcc", "lat": 52.5, "lon": 21.5, "seen_pos": 0}], now - 30)
        _poll(self.conn)

        rows = self.conn.execute("SELECT ts FROM positions").fetchall()
        assert [r["ts"] for r in rows] == [now]
        assert _active["aabbcc"]["last_pos_ts"] == now

    def test_anonymous_first_sighting_enqueues_anon_alert(self, monkeypatch):
        """First sighting of a non-ICAO (anonymous) hex queues an "anon" alert
        with the standard tuple shape, once per ICAO."""
        from readsbstats import collector
        monkeypatch.setattr(config, "TELEGRAM_ANONYMOUS_ALERT", 1)
        queued = []
        monkeypatch.setattr(collector, "_enqueue_alert", queued.append)

        self._write_json([{"hex": "dd85cb", "lat": 52.0, "lon": 21.0, "seen_pos": 0}])
        collector._poll(self.conn)

        assert len(queued) == 1
        item = queued[0]
        assert item[0] == "anon" and item[1] == "dd85cb"
        assert len(item) == 7   # same shape _dispatch_one expects for mil/int
        assert "dd85cb" in collector._notified_icao

        # Next poll of the same flight must not re-alert.
        self._write_json([{"hex": "dd85cb", "lat": 52.0, "lon": 21.1, "seen_pos": 0}],
                         time.time() + 5)
        collector._poll(self.conn)
        assert len(queued) == 1

    def test_anonymous_alert_muted_by_config(self, monkeypatch):
        from readsbstats import collector
        monkeypatch.setattr(config, "TELEGRAM_ANONYMOUS_ALERT", 0)
        queued = []
        monkeypatch.setattr(collector, "_enqueue_alert", queued.append)
        self._write_json([{"hex": "dd85cb", "lat": 52.0, "lon": 21.0, "seen_pos": 0}])
        collector._poll(self.conn)
        assert queued == []

    def test_notifications_run_in_daemon_thread(self, monkeypatch):
        """notify_military must be called from a non-main daemon thread."""
        import threading as _threading
        from readsbstats import collector, notifier

        notify_threads: list[_threading.Thread] = []

        def capture_thread(*a):
            notify_threads.append(_threading.current_thread())

        monkeypatch.setattr(notifier, "notify_military", capture_thread)
        self.conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, flags) "
            "VALUES ('aabbcc', 'MIL-1', 'C130', 1)"
        )
        self.conn.commit()

        from readsbstats.collector import _poll
        self._write_json([{"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0}])
        _poll(self.conn)
        collector._drain_notifications(timeout=2.0)

        assert len(notify_threads) == 1
        assert notify_threads[0] is not _threading.main_thread()
        assert notify_threads[0].daemon


# ---------------------------------------------------------------------------
# _load_active
# ---------------------------------------------------------------------------

class TestLoadActive:
    @pytest.fixture(autouse=True)
    def setup(self):
        _reset_collector_state()
        enrichment.clear_cache()
        self.conn = make_db()
        yield
        self.conn.close()

    def test_populates_active_from_db(self):
        from readsbstats.collector import _load_active, _active
        self.conn.execute(
            "INSERT INTO flights (icao_hex, first_seen, last_seen, total_positions) "
            "VALUES ('aabbcc', 1000000, 1003600, 10)"
        )
        fid = self.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        self.conn.execute(
            "INSERT INTO active_flights (icao_hex, flight_id, last_seen) VALUES ('aabbcc',?,1003600)",
            (fid,),
        )
        self.conn.commit()

        _load_active(self.conn)

        assert "aabbcc" in _active
        assert _active["aabbcc"]["flight_id"] == fid
        assert _active["aabbcc"]["last_seen"] == 1003600
        assert _active["aabbcc"]["last_pos_ts"] == 1003600

    def test_empty_active_flights_table_clears_active(self):
        from readsbstats.collector import _load_active, _active
        _active["stale"] = {"flight_id": 99, "last_seen": 0, "last_pos_ts": 0}
        _load_active(self.conn)
        assert len(_active) == 0

    def test_last_pos_ts_uses_position_ts_not_active_flights_last_seen(self):
        """After restart, last_pos_ts must come from positions.ts, not active_flights.last_seen.

        active_flights.last_seen is written only when the flight opens and never
        updated.  If the collector ran for two hours, accumulated positions, then
        restarted, active_flights.last_seen is hours in the past.  Using it as
        last_pos_ts makes dt huge on the next poll, so implied_kts is tiny and
        the ghost filter passes any position — effectively disabled.
        """
        from readsbstats.collector import _load_active, _active
        self.conn.execute(
            "INSERT INTO flights (icao_hex, first_seen, last_seen, total_positions) "
            "VALUES ('aabbcc', 1000000, 1007200, 100)"
        )
        fid = self.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        # active_flights.last_seen records the flight *open* time, not last pos
        self.conn.execute(
            "INSERT INTO active_flights (icao_hex, flight_id, last_seen) VALUES ('aabbcc',?,1000000)",
            (fid,),
        )
        # Positions accumulated over two hours; most recent at ts=1007200
        insert_position(self.conn, fid, 1007200, lat=52.0, lon=21.0)
        self.conn.commit()

        _load_active(self.conn)

        # Must use position ts (1007200), NOT active_flights.last_seen (1000000)
        assert _active["aabbcc"]["last_pos_ts"] == 1007200

    def _seed_active(self, icao, squawk=None, last_seen=1003600, af_last_seen=None):
        fid = self.conn.execute(
            "INSERT INTO flights (icao_hex, first_seen, last_seen, total_positions, squawk) "
            "VALUES (?, 1000000, ?, 10, ?)", (icao, last_seen, squawk),
        ).lastrowid
        self.conn.execute(
            "INSERT INTO active_flights (icao_hex, flight_id, last_seen) VALUES (?,?,?)",
            (icao, fid, af_last_seen if af_last_seen is not None else last_seen),
        )
        self.conn.commit()
        return fid

    def test_restores_squawk_dedupe_for_emergency_flights(self):
        """A2611-11: an open flight whose latest squawk is an emergency code is
        back in _squawk_notified, so the restart does not re-alert it."""
        from readsbstats import collector
        emerg = self._seed_active("aabbcc", squawk="7700")
        normal = self._seed_active("ddeeff", squawk="1234")
        nosq = self._seed_active("112233", squawk=None)
        collector._load_active(self.conn)
        assert emerg in collector._squawk_notified
        assert normal not in collector._squawk_notified
        assert nosq not in collector._squawk_notified

    def test_squawk_dedupe_is_rebuilt_not_accumulated(self):
        """_load_active is a full reload: stale dedupe ids of flights that are
        no longer active are dropped."""
        from readsbstats import collector
        collector._squawk_notified.add(99999)
        fid = self._seed_active("aabbcc", squawk="7600")
        collector._load_active(self.conn)
        assert collector._squawk_notified == {fid}

    def test_last_seen_restored_from_flight_not_open_time(self):
        """active_flights.last_seen is the OPEN time and is never updated;
        the restored in-memory last_seen must be the flight's latest fix,
        else a flight open longer than the gap is split on the first poll."""
        from readsbstats import collector
        self._seed_active("aabbcc", last_seen=1007200, af_last_seen=1000000)
        collector._load_active(self.conn)
        assert collector._active["aabbcc"]["last_seen"] == 1007200

    def test_multiple_entries_all_loaded(self):
        from readsbstats.collector import _load_active, _active
        for i, icao in enumerate(["aabbcc", "ddeeff", "112233"]):
            self.conn.execute(
                "INSERT INTO flights (icao_hex, first_seen, last_seen, total_positions) "
                "VALUES (?,1000000,1003600,5)", (icao,),
            )
            fid = self.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            self.conn.execute(
                "INSERT INTO active_flights (icao_hex, flight_id, last_seen) VALUES (?,?,?)",
                (icao, fid, 1000000 + i),
            )
        self.conn.commit()
        _load_active(self.conn)
        assert len(_active) == 3

    def test_last_gs_restored_from_latest_position(self):
        """After restart, last_gs must come from the most recent position's gs."""
        from readsbstats.collector import _load_active, _active
        self.conn.execute(
            "INSERT INTO flights (icao_hex, first_seen, last_seen, total_positions) "
            "VALUES ('aabbcc', 1000, 1020, 3)"
        )
        fid = self.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        self.conn.execute(
            "INSERT INTO active_flights (icao_hex, flight_id, last_seen) VALUES ('aabbcc',?,1000)",
            (fid,),
        )
        insert_position(self.conn, fid, 1010, lat=52.0, lon=21.0, gs=100.0)
        insert_position(self.conn, fid, 1020, lat=52.1, lon=21.1, gs=120.0)
        self.conn.commit()
        _load_active(self.conn)
        assert _active["aabbcc"]["last_gs"] == pytest.approx(120.0)

    def test_last_gs_none_when_latest_position_has_null_gs(self):
        """If the most recent position has NULL gs, last_gs must be None."""
        from readsbstats.collector import _load_active, _active
        self.conn.execute(
            "INSERT INTO flights (icao_hex, first_seen, last_seen, total_positions) "
            "VALUES ('aabbcc', 1000, 1020, 2)"
        )
        fid = self.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        self.conn.execute(
            "INSERT INTO active_flights (icao_hex, flight_id, last_seen) VALUES ('aabbcc',?,1000)",
            (fid,),
        )
        insert_position(self.conn, fid, 1010, lat=52.0, lon=21.0, gs=100.0)
        insert_position(self.conn, fid, 1020, lat=52.1, lon=21.1, gs=None)
        self.conn.commit()
        _load_active(self.conn)
        assert _active["aabbcc"]["last_gs"] is None

    def test_last_gs_none_when_no_positions(self):
        """Active flight with no positions must have last_gs=None."""
        from readsbstats.collector import _load_active, _active
        self.conn.execute(
            "INSERT INTO flights (icao_hex, first_seen, last_seen, total_positions) "
            "VALUES ('aabbcc', 1000, 1000, 0)"
        )
        fid = self.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        self.conn.execute(
            "INSERT INTO active_flights (icao_hex, flight_id, last_seen) VALUES ('aabbcc',?,1000)",
            (fid,),
        )
        self.conn.commit()
        _load_active(self.conn)
        assert _active["aabbcc"]["last_gs"] is None

    def test_load_active_picks_highest_ts_not_highest_id(self):
        """_load_active must restore the latest fix by timestamp. Insert rows
        out of ts order so rowid order and ts order disagree."""
        from readsbstats.collector import _load_active, _active
        self.conn.execute(
            "INSERT INTO flights (icao_hex, first_seen, last_seen) VALUES ('abc123', 100, 200)"
        )
        fid = self.conn.execute("SELECT id FROM flights").fetchone()[0]
        self.conn.execute(
            "INSERT INTO active_flights (icao_hex, flight_id, last_seen) VALUES ('abc123', ?, 200)",
            (fid,),
        )
        # Lower rowid, HIGHER ts first; then higher rowid, LOWER ts — the old
        # ORDER BY id DESC wrongly picks the second one.
        insert_position(self.conn, fid, 200, lat=52.0, lon=21.0,
                        source_type="adsb_icao")
        insert_position(self.conn, fid, 150, lat=53.0, lon=20.0,
                        source_type="adsb_icao")
        self.conn.commit()
        _load_active(self.conn)
        assert _active["abc123"]["last_pos_ts"] == 200
        assert _active["abc123"]["last_lat"] == pytest.approx(52.0)


# ---------------------------------------------------------------------------
# _enrich — aircraft_db lookup + field merging
# ---------------------------------------------------------------------------

class TestEnrich:
    @pytest.fixture(autouse=True)
    def setup(self):
        enrichment.clear_cache()
        self.conn = make_db()
        yield
        self.conn.close()

    def test_no_db_row_returns_original_fields(self):
        from readsbstats.collector import _enrich
        reg, atype, tdesc, flags, found = _enrich(self.conn, "aabbcc", "SP-ABC", "B738")
        assert reg == "SP-ABC"
        assert atype == "B738"
        assert tdesc is None
        assert flags == 0
        assert found is False

    def test_db_row_fills_missing_registration(self):
        from readsbstats.collector import _enrich
        self.conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, type_desc, flags) "
            "VALUES ('488001', 'SP-DB', 'A320', 'AIRBUS A320', 0)"
        )
        self.conn.commit()
        reg, atype, tdesc, flags, found = _enrich(self.conn, "488001", None, None)
        assert reg == "SP-DB"
        assert atype == "A320"
        assert tdesc == "AIRBUS A320"
        assert found is True

    def test_existing_registration_not_overwritten(self):
        from readsbstats.collector import _enrich
        self.conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, type_desc, flags) "
            "VALUES ('488001', 'SP-DB', 'A320', 'AIRBUS A320', 0)"
        )
        self.conn.commit()
        reg, _, _, _, _ = _enrich(self.conn, "488001", "SP-ORIG", None)
        assert reg == "SP-ORIG"

    def test_military_flags_returned(self):
        from readsbstats.collector import _enrich
        self.conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, type_desc, flags) "
            "VALUES ('488001', 'MIL', 'C130', 'HERCULES', 1)"
        )
        self.conn.commit()
        _, _, _, flags, found = _enrich(self.conn, "488001", None, None)
        assert flags == 1
        assert found is True


# ---------------------------------------------------------------------------
# _read_aircraft_json — error paths
# ---------------------------------------------------------------------------

class TestReadAircraftJson:
    @pytest.fixture(autouse=True)
    def setup(self):
        _reset_collector_state()
        yield

    def test_missing_file_returns_none(self, monkeypatch, tmp_path):
        from readsbstats import config
        from readsbstats.collector import _read_aircraft_json
        monkeypatch.setattr(config, "AIRCRAFT_JSON", str(tmp_path / "nonexistent.json"))
        from readsbstats import collector
        monkeypatch.setattr(collector, "config", config)
        assert _read_aircraft_json() is None

    def test_invalid_json_returns_none(self, monkeypatch, tmp_path):
        from readsbstats import config
        from readsbstats.collector import _read_aircraft_json
        bad_file = tmp_path / "aircraft.json"
        bad_file.write_text("{ this is not valid json")
        monkeypatch.setattr(config, "AIRCRAFT_JSON", str(bad_file))
        from readsbstats import collector
        monkeypatch.setattr(collector, "config", config)
        assert _read_aircraft_json() is None


# ---------------------------------------------------------------------------
# _close_flight: row is None — line 194
# ---------------------------------------------------------------------------

class TestCloseFlightOrphanedState:
    """Active state exists but the flights row has been deleted → row is None path."""

    @pytest.fixture(autouse=True)
    def setup(self):
        _reset_collector_state()
        self.conn = make_db()
        yield
        self.conn.close()

    def test_orphaned_active_state_does_not_raise(self):
        from readsbstats import collector
        collector._active["zzz001"] = {
            "flight_id": 99999, "last_seen": 1000, "last_pos_ts": 999
        }
        # flight_id 99999 does not exist in flights table
        with self.conn:
            collector._close_flight(self.conn, "zzz001")
        assert "zzz001" not in collector._active


# ---------------------------------------------------------------------------
# Notification exception handler in _poll — lines 477-478
# ---------------------------------------------------------------------------

class TestNotificationException:
    @pytest.fixture(autouse=True)
    def setup(self, monkeypatch, tmp_path):
        _reset_collector_state()
        enrichment.clear_cache()
        self.conn = make_db()
        self.json_path = tmp_path / "aircraft.json"
        monkeypatch.setattr("readsbstats.config.AIRCRAFT_JSON", str(self.json_path))
        monkeypatch.setattr("readsbstats.collector.config", config)
        yield
        self.conn.close()

    def _write_json(self, aircraft, now=None):
        self.json_path.write_text(
            json.dumps({"now": now or time.time(), "aircraft": aircraft})
        )

    def test_squawk_notification_exception_does_not_crash_poll(self, monkeypatch):
        from readsbstats import notifier
        # Telegram must be enabled, otherwise _poll() never enqueues the alert
        # and the failure path below is silently skipped.
        monkeypatch.setattr(config, "TELEGRAM_TOKEN", "tok")
        monkeypatch.setattr(config, "TELEGRAM_CHAT_ID", "123")
        monkeypatch.setattr(notifier, "notify_military",    lambda *a: None)
        monkeypatch.setattr(notifier, "notify_interesting", lambda *a: None)

        called = []

        def bad_squawk(*a):
            called.append(a)
            raise RuntimeError("send failed")
        monkeypatch.setattr(notifier, "notify_squawk", bad_squawk)

        self._write_json([
            {"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0, "squawk": "7700"}
        ])

        from readsbstats.collector import _poll
        from readsbstats import collector
        _poll(self.conn)  # must not raise
        collector._drain_notifications(timeout=1.0)  # alerts dispatch on the consumer thread
        assert called, "notify_squawk was never reached - failure path not exercised"


# ---------------------------------------------------------------------------
# _load_notified — lines 520-529
# ---------------------------------------------------------------------------

class TestLoadNotified:
    @pytest.fixture(autouse=True)
    def setup(self):
        _reset_collector_state()
        self.conn = make_db()
        yield
        self.conn.close()

    def test_loads_military_icao(self):
        from readsbstats import collector
        self.conn.execute(
            "INSERT INTO flights (icao_hex, first_seen, last_seen) VALUES ('ae0001', 1000, 1000)"
        )
        self.conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, flags) VALUES ('ae0001', 'MIL-1', 1)"
        )
        self.conn.commit()
        collector._load_notified(self.conn)
        assert "ae0001" in collector._notified_icao

    def test_loads_interesting_icao(self):
        from readsbstats import collector
        self.conn.execute(
            "INSERT INTO flights (icao_hex, first_seen, last_seen) VALUES ('int001', 1000, 1000)"
        )
        self.conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, flags) VALUES ('int001', 'INT-1', 2)"
        )
        self.conn.commit()
        collector._load_notified(self.conn)
        assert "int001" in collector._notified_icao

    def test_ignores_ordinary_aircraft(self):
        # Use a real state-allocated hex (Poland 0x488000-0x48FFFF) — a
        # synthetic mnemonic like 'ord001' would now be flagged as anonymous
        # by the icao_ranges check (no state block contains 'ord').
        from readsbstats import collector
        self.conn.execute(
            "INSERT INTO flights (icao_hex, first_seen, last_seen) VALUES ('488042', 1000, 1000)"
        )
        self.conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, flags) VALUES ('488042', 'ORD-1', 0)"
        )
        self.conn.commit()
        collector._load_notified(self.conn)
        assert "488042" not in collector._notified_icao

    def test_empty_db_leaves_set_empty(self):
        from readsbstats import collector
        collector._load_notified(self.conn)
        assert len(collector._notified_icao) == 0

    def test_loads_anonymous_icao_without_aircraft_db_row(self):
        """Non-ICAO hex (e.g. dd85cb) won't have an aircraft_db entry — the
        computed-at-query-time anon CASE must still pull it into the notified
        set so a restart doesn't re-alert."""
        from readsbstats import collector
        self.conn.execute(
            "INSERT INTO flights (icao_hex, first_seen, last_seen) VALUES ('dd85cb', 1000, 1000)"
        )
        self.conn.commit()
        collector._load_notified(self.conn)
        assert "dd85cb" in collector._notified_icao

    def test_does_not_load_state_allocated_icao_without_flags(self):
        """Polish-allocated hex with no military/interesting flag must not be
        pre-loaded — that would suppress the FIRST real alert when we later
        spot it."""
        from readsbstats import collector
        self.conn.execute(
            "INSERT INTO flights (icao_hex, first_seen, last_seen) VALUES ('488001', 1000, 1000)"
        )
        self.conn.commit()
        collector._load_notified(self.conn)
        assert "488001" not in collector._notified_icao

    def test_loads_adsbx_only_flagged_icao(self):
        """BE-4 (Audit 2026-05-31): a flight flagged interesting/military ONLY
        via adsbx_overrides (airplanes.live) with no aircraft_db row must be
        pre-loaded into the dedupe set, or a collector restart re-alerts for it.
        """
        from readsbstats import collector
        # State-allocated Polish hex so the anonymous CASE can't mask the test;
        # the ONLY flag source is adsbx_overrides.
        self.conn.execute(
            "INSERT INTO flights (icao_hex, first_seen, last_seen) VALUES ('488042', 1000, 1000)"
        )
        self.conn.execute(
            "INSERT INTO adsbx_overrides "
            "(icao_hex, flags, first_seen, last_seen) VALUES ('488042', 2, 1, 1)"
        )
        self.conn.commit()
        collector._load_notified(self.conn)
        assert "488042" in collector._notified_icao

    def test_many_flights_per_aircraft_mixed_flags(self):
        """The flag predicate is evaluated once per distinct aircraft (the
        10 KB anonymous-range CASE per flight row cost 3.7 s at startup on
        the Pi). Repeat flights of flagged + ordinary aircraft must still
        yield exactly the flagged set."""
        from readsbstats import collector
        rows = [(icao, t, t) for icao in ("ae0001", "488042", "dd85cb")
                for t in range(1000, 1010)]
        self.conn.executemany(
            "INSERT INTO flights (icao_hex, first_seen, last_seen) VALUES (?, ?, ?)", rows
        )
        self.conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, flags) VALUES ('ae0001', 'MIL-1', 1)"
        )
        self.conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, flags) VALUES ('488042', 'ORD-1', 0)"
        )
        self.conn.commit()
        collector._load_notified(self.conn)
        # ae0001 military, dd85cb anonymous (non-ICAO); 488042 ordinary.
        assert collector._notified_icao == {"ae0001", "dd85cb"}


# ---------------------------------------------------------------------------
# _dispatch_one — routes a queued notification tuple to the right notify_* helper
# ---------------------------------------------------------------------------

class TestDispatchOne:
    def test_routes_anon_kind_to_notify_anonymous(self, monkeypatch):
        from readsbstats import collector, notifier
        captured = {}
        def fake_anon(icao, reg, cs, td, at, dist):
            captured["args"] = (icao, reg, cs, td, at, dist)
        monkeypatch.setattr(notifier, "notify_anonymous", fake_anon)
        # Mirror the tuple shape that _poll() appends for kind="anon" — same
        # shape as the existing "mil" / "int" tuples.
        collector._dispatch_one(
            ("anon", "dd85cb", None, None, None, None, 107.1)
        )
        assert captured["args"] == ("dd85cb", None, None, None, None, 107.1)

    def test_mil_still_routes_to_notify_military(self, monkeypatch):
        # Regression guard — adding the anon branch must not break the
        # existing routing for military/interesting/squawk.
        from readsbstats import collector, notifier
        captured = []
        monkeypatch.setattr(notifier, "notify_military",
                            lambda *a: captured.append(("mil", a)))
        monkeypatch.setattr(notifier, "notify_anonymous",
                            lambda *a: captured.append(("anon", a)))
        collector._dispatch_one(("mil", "abc123", "REG", "CS", "Type", "TYP", 50.0))
        assert captured == [("mil", ("abc123", "REG", "CS", "Type", "TYP", 50.0))]

    def test_unknown_kind_logs_warning(self, monkeypatch, caplog):
        # Audit-13 A13-027: a typo or future-version notification kind
        # used to vanish silently. Now logs a warning so the alert loss
        # is visible in journalctl.
        from readsbstats import collector
        import logging
        with caplog.at_level(logging.WARNING, logger="collector"):
            collector._dispatch_one(("xyz", "abc123"))
        assert any("xyz" in rec.message for rec in caplog.records)

    def test_arity_mismatch_drops_and_warns(self, monkeypatch, caplog):
        """A known kind with the wrong tuple length must be dropped with a
        warning (an IndexError here would count as a dispatch error and
        silently lose the alert)."""
        from readsbstats import collector, notifier
        import logging
        called = []
        monkeypatch.setattr(notifier, "notify_military",
                            lambda *a: called.append(a))
        with caplog.at_level(logging.WARNING, logger="collector"):
            collector._dispatch_one(("mil", "abc123"))   # 2 fields, expects 7
        assert called == []
        assert any("expected 7 fields, got 2" in rec.message
                   for rec in caplog.records)


# ---------------------------------------------------------------------------
# _check_daily_summary — lines 534-544
# ---------------------------------------------------------------------------

class TestCheckDailySummary:
    @pytest.fixture(autouse=True)
    def setup(self, monkeypatch):
        from readsbstats import collector
        collector._last_summary_date = None
        collector._summary_time_warned = False
            # Enable Telegram by default for daily summary tests
        monkeypatch.setattr(config, "TELEGRAM_TOKEN", "tok")
        monkeypatch.setattr(config, "TELEGRAM_CHAT_ID", "123")
        # The summary is handed to the dispatch queue; collect it here.
        self.queued: list[tuple] = []
        monkeypatch.setattr(collector, "_enqueue_alert",
                            lambda item: self.queued.append(item) or True)
        yield
        from readsbstats import collector as _collector
        _collector._last_summary_date = None
        _collector._summary_time_warned = False
    
    def _patch_now(self, monkeypatch, dt):
        from readsbstats import collector

        class _FakeDT(_real_dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return dt

        monkeypatch.setattr(collector.datetime, "datetime", _FakeDT)

    def _deliver(self, monkeypatch, conn, result=True):
        """Dispatch the queued summary the way the consumer thread does."""
        from readsbstats import collector, notifier
        monkeypatch.setattr(notifier, "_send", lambda text: result)
        monkeypatch.setattr(notifier._thread_local, "conn", conn, raising=False)
        return collector._dispatch_one(self.queued.pop())

    @staticmethod
    def _stored_date(conn):
        row = conn.execute(
            "SELECT value FROM meta WHERE key='last_summary_date'").fetchone()
        return row and row[0]

    def test_sends_at_matching_time(self, monkeypatch):
        from readsbstats import collector, notifier
        sent = []
        monkeypatch.setattr(notifier, "build_daily_summary",
                            lambda c: sent.append(1) or "summary")
        monkeypatch.setattr(config, "TELEGRAM_SUMMARY_TIME", "21:00")
        self._patch_now(monkeypatch, _real_dt.datetime(2026, 4, 14, 21, 0))

        conn = make_db()
        collector._check_daily_summary(conn)
        conn.close()

        assert sent == [1]
        assert collector._last_summary_date == _real_dt.date(2026, 4, 14)

    def test_sends_after_matching_time_same_day(self, monkeypatch):
        """audit 2026-06-15: fire on the first poll AT OR AFTER the configured
        time, not only on the exact minute — a busy poll loop (mid-purge) can
        skip the target minute entirely and drop that day's summary."""
        from readsbstats import collector, notifier
        sent = []
        monkeypatch.setattr(notifier, "build_daily_summary",
                            lambda c: sent.append(1) or "summary")
        monkeypatch.setattr(config, "TELEGRAM_SUMMARY_TIME", "09:30")
        self._patch_now(monkeypatch, _real_dt.datetime(2026, 4, 14, 9, 33))  # 3 min past

        conn = make_db()
        collector._check_daily_summary(conn)
        conn.close()

        assert sent == [1]

    def test_does_not_resend_after_restart_same_day(self, monkeypatch):
        """audit 2026-06-15: the last-summary date persists in `meta`, so a
        restart after the summary time (which resets the in-memory global)
        does not re-send that day's summary."""
        from readsbstats import collector, notifier
        sent = []
        monkeypatch.setattr(notifier, "build_daily_summary",
                            lambda c: sent.append(1) or "summary")
        monkeypatch.setattr(config, "TELEGRAM_SUMMARY_TIME", "09:30")

        conn = make_db()
        self._patch_now(monkeypatch, _real_dt.datetime(2026, 4, 14, 9, 30))
        collector._check_daily_summary(conn)
        assert sent == [1]
        assert self.queued == [("sum", "summary", "2026-04-14")]
        assert self._stored_date(conn) is None      # queued is not delivered
        assert self._deliver(monkeypatch, conn) is True
        assert self._stored_date(conn) == "2026-04-14"

        # Simulate a restart: in-memory global resets, reload from meta.
        collector._last_summary_date = None
        collector._load_last_summary_date(conn)
        self._patch_now(monkeypatch, _real_dt.datetime(2026, 4, 14, 14, 0))  # later same day
        collector._check_daily_summary(conn)
        conn.close()
        assert sent == [1]   # NOT re-sent

    def test_undelivered_summary_is_sent_after_a_restart(self, monkeypatch):
        """Telegram was unreachable at summary time and the collector restarts
        the same evening: the summary goes out then. The next day it is stale."""
        from readsbstats import collector, notifier
        sent = []
        monkeypatch.setattr(notifier, "build_daily_summary",
                            lambda c: sent.append(1) or "summary")
        monkeypatch.setattr(config, "TELEGRAM_SUMMARY_TIME", "21:00")
        conn = make_db()
        self._patch_now(monkeypatch, _real_dt.datetime(2026, 4, 14, 21, 0))
        collector._check_daily_summary(conn)
        assert not self._deliver(monkeypatch, conn, result=notifier.RetryLater())
        assert self._stored_date(conn) is None

        for now, builds in ((_real_dt.datetime(2026, 4, 14, 22, 0), 2),
                            (_real_dt.datetime(2026, 4, 15, 22, 0), 2)):
            collector._last_summary_date = None
            self._patch_now(monkeypatch, now)
            collector._load_last_summary_date(conn)
            collector._check_daily_summary(conn)
            assert len(sent) == builds, now
        conn.close()

    def test_no_retroactive_send_on_restart_after_time(self, monkeypatch):
        """audit 2026-06-15 review: a (re)start with no same-day record, after the
        configured time, must NOT retroactively send today's summary (matches the
        pre-fix no-catch-up behavior). It still fires on the next day's crossing,
        and a live collector busy through the minute still fires (covered above)."""
        from readsbstats import collector, notifier
        sent = []
        monkeypatch.setattr(notifier, "build_daily_summary",
                            lambda c: sent.append(1) or "summary")
        monkeypatch.setattr(config, "TELEGRAM_SUMMARY_TIME", "08:00")
        conn = make_db()  # fresh — no meta row
        self._patch_now(monkeypatch, _real_dt.datetime(2026, 4, 14, 14, 0))  # already past 08:00
        collector._load_last_summary_date(conn)   # should seed today → no retroactive send
        collector._check_daily_summary(conn)
        assert sent == []
        self._patch_now(monkeypatch, _real_dt.datetime(2026, 4, 15, 8, 0))
        collector._check_daily_summary(conn)
        conn.close()
        assert sent == [1]   # fires on the next day's crossing

    def test_corrupt_meta_value_logged_and_ignored(self, monkeypatch, caplog):
        """A corrupt persisted date must be logged (not silently swallowed) and
        treated as 'no record'. audit 2026-06-15 review #1."""
        import logging
        from readsbstats import collector
        monkeypatch.setattr(config, "TELEGRAM_SUMMARY_TIME", "08:00")
        self._patch_now(monkeypatch, _real_dt.datetime(2026, 4, 14, 7, 0))  # before time → no seed
        conn = make_db()
        conn.execute("INSERT INTO meta(key, value) VALUES('last_summary_date', 'not-a-date')")
        conn.commit()
        collector._last_summary_date = _real_dt.date(2020, 1, 1)  # sentinel to prove it's cleared
        with caplog.at_level(logging.WARNING):
            collector._load_last_summary_date(conn)
        conn.close()
        assert collector._last_summary_date is None
        assert any("last_summary_date" in r.getMessage() for r in caplog.records)

    def test_does_not_send_at_wrong_time(self, monkeypatch):
        from readsbstats import collector, notifier
        sent = []
        monkeypatch.setattr(notifier, "build_daily_summary",
                            lambda c: sent.append(1) or "summary")
        monkeypatch.setattr(config, "TELEGRAM_SUMMARY_TIME", "21:00")
        self._patch_now(monkeypatch, _real_dt.datetime(2026, 4, 14, 15, 30))

        conn = make_db()
        collector._check_daily_summary(conn)
        conn.close()

        assert not sent

    def test_does_not_send_twice_same_day(self, monkeypatch):
        from readsbstats import collector, notifier
        sent = []
        monkeypatch.setattr(notifier, "build_daily_summary",
                            lambda c: sent.append(1) or "summary")
        monkeypatch.setattr(config, "TELEGRAM_SUMMARY_TIME", "21:00")
        self._patch_now(monkeypatch, _real_dt.datetime(2026, 4, 14, 21, 0))

        conn = make_db()
        collector._check_daily_summary(conn)
        collector._check_daily_summary(conn)  # same date → no second send
        conn.close()

        assert len(sent) == 1

    def test_invalid_summary_time_is_noop(self, monkeypatch):
        from readsbstats import collector, notifier
        sent = []
        monkeypatch.setattr(notifier, "build_daily_summary",
                            lambda c: sent.append(1) or "summary")
        monkeypatch.setattr(config, "TELEGRAM_SUMMARY_TIME", "not:valid:time")

        conn = make_db()
        collector._check_daily_summary(conn)
        conn.close()

        assert not sent

    def test_empty_summary_time_disables(self, monkeypatch):
        from readsbstats import collector, notifier
        sent = []
        monkeypatch.setattr(notifier, "build_daily_summary",
                            lambda c: sent.append(1) or "summary")
        monkeypatch.setattr(config, "TELEGRAM_SUMMARY_TIME", "")
        self._patch_now(monkeypatch, _real_dt.datetime(2026, 4, 14, 21, 0))

        conn = make_db()
        collector._check_daily_summary(conn)
        conn.close()

        assert not sent

    def test_off_summary_time_disables(self, monkeypatch):
        from readsbstats import collector, notifier
        sent = []
        monkeypatch.setattr(notifier, "build_daily_summary",
                            lambda c: sent.append(1) or "summary")
        monkeypatch.setattr(config, "TELEGRAM_SUMMARY_TIME", "off")
        self._patch_now(monkeypatch, _real_dt.datetime(2026, 4, 14, 21, 0))

        conn = make_db()
        collector._check_daily_summary(conn)
        conn.close()

        assert not sent

    def test_non_numeric_summary_time_warns_once_and_disables(self, monkeypatch, caplog):
        """'ab:cd' has the right shape but int() fails: warn exactly once across
        repeated polls and never send."""
        import logging
        from readsbstats import collector, notifier
        sent = []
        monkeypatch.setattr(notifier, "build_daily_summary",
                            lambda c: sent.append(1) or "summary")
        monkeypatch.setattr(config, "TELEGRAM_SUMMARY_TIME", "ab:cd")
        self._patch_now(monkeypatch, _real_dt.datetime(2026, 4, 14, 21, 0))

        assert collector._parse_summary_time() is None
        conn = make_db()
        with caplog.at_level(logging.WARNING, logger="collector"):
            collector._check_daily_summary(conn)
            collector._check_daily_summary(conn)
        conn.close()

        assert sent == []
        warns = [r for r in caplog.records if "RSBS_SUMMARY_TIME" in r.getMessage()]
        assert len(warns) == 1
        assert "'ab:cd'" in warns[0].getMessage()
        assert collector._summary_time_warned is True

    def test_telegram_disabled_skips_summary(self, monkeypatch):
        """Without a configured bot the summary is never built or sent, and no
        last-summary date is recorded."""
        from readsbstats import collector, notifier
        sent = []
        monkeypatch.setattr(notifier, "build_daily_summary",
                            lambda c: sent.append(1) or "summary")
        monkeypatch.setattr(config, "TELEGRAM_TOKEN", "")
        monkeypatch.setattr(config, "TELEGRAM_CHAT_ID", "")
        monkeypatch.setattr(config, "TELEGRAM_SUMMARY_TIME", "21:00")
        self._patch_now(monkeypatch, _real_dt.datetime(2026, 4, 14, 21, 0))

        conn = make_db()
        collector._check_daily_summary(conn)
        row = conn.execute(
            "SELECT 1 FROM meta WHERE key='last_summary_date'").fetchone()
        conn.close()

        assert sent == []
        assert collector._last_summary_date is None
        assert row is None

    def test_load_last_summary_date_tolerates_missing_meta_table(self, monkeypatch):
        """A sqlite error reading `meta` (e.g. table not there yet) must not
        propagate out of startup, and leaves the in-memory gate untouched."""
        from readsbstats import collector
        conn = sqlite3.connect(":memory:")   # no schema at all
        try:
            collector._last_summary_date = _real_dt.date(2026, 1, 2)
            collector._load_last_summary_date(conn)   # must not raise
            assert collector._last_summary_date == _real_dt.date(2026, 1, 2)
        finally:
            conn.close()

    def test_save_summary_date_logs_sqlite_error(self, caplog):
        """Persistence failure is logged with a traceback and swallowed (the
        summary itself must still go out)."""
        import logging
        from readsbstats import collector
        conn = sqlite3.connect(":memory:")   # no meta table -> OperationalError
        try:
            with caplog.at_level(logging.ERROR, logger="collector"):
                collector._save_summary_date(conn, "last_summary_date", "2026-04-14")
        finally:
            conn.close()
        recs = [r for r in caplog.records
                if "could not persist last_summary_date" in r.getMessage()]
        assert len(recs) == 1 and recs[0].exc_info is not None

    def test_summary_still_sent_when_persistence_fails(self, monkeypatch):
        from readsbstats import collector, notifier
        sent = []
        monkeypatch.setattr(notifier, "build_daily_summary",
                            lambda c: sent.append(1) or "summary")
        monkeypatch.setattr(config, "TELEGRAM_SUMMARY_TIME", "21:00")
        self._patch_now(monkeypatch, _real_dt.datetime(2026, 4, 14, 21, 0))
        conn = sqlite3.connect(":memory:")   # no meta table
        try:
            collector._check_daily_summary(conn)
        finally:
            conn.close()
        assert sent == [1]
        assert collector._last_summary_date == _real_dt.date(2026, 4, 14)

    def test_invalid_summary_time_logs_warning(self, monkeypatch, caplog):
        """Invalid HH:MM like '25:00' or 'abc' logs a warning once."""
        import logging
        from readsbstats import collector, notifier
        sent = []
        monkeypatch.setattr(notifier, "build_daily_summary",
                            lambda c: sent.append(1) or "summary")
        monkeypatch.setattr(config, "TELEGRAM_SUMMARY_TIME", "25:99")
        self._patch_now(monkeypatch, _real_dt.datetime(2026, 4, 14, 21, 0))

        conn = make_db()
        with caplog.at_level(logging.WARNING):
            collector._check_daily_summary(conn)
        conn.close()

        assert not sent
        assert any("RSBS_SUMMARY_TIME" in r.message for r in caplog.records)

    def test_summary_exception_is_swallowed(self, monkeypatch):
        from readsbstats import collector, notifier

        called = []

        def bad_summary(c):
            called.append(c)
            raise RuntimeError("send failed")

        monkeypatch.setattr(notifier, "build_daily_summary", bad_summary)
        monkeypatch.setattr(config, "TELEGRAM_SUMMARY_TIME", "21:00")
        self._patch_now(monkeypatch, _real_dt.datetime(2026, 4, 14, 21, 0))

        conn = make_db()
        collector._check_daily_summary(conn)  # must not raise
        conn.close()
        assert called, "build_daily_summary was never reached - failure path not exercised"


# ---------------------------------------------------------------------------
# main() — lines 552-592
# ---------------------------------------------------------------------------

class TestMain:
    @pytest.fixture(autouse=True)
    def setup(self, monkeypatch):
        _reset_collector_state()
        enrichment.clear_cache()
        from readsbstats import (adsbx_enricher, collector, metrics_collector, route_enricher)
        collector._running = True
        # Stub the daemon threads main() spawns: the watchdog busy-loops with
        # monkeypatched sleep, and run_background_migrations would close the
        # shared in-memory connection out from under the main loop.
        monkeypatch.setattr(database, "run_background_migrations",
                            lambda *a, **kw: None)
        monkeypatch.setattr(collector, "_watchdog_loop", lambda: None)
        # The enricher/metrics threads loop forever: they would outlive the test
        # on its (closed) shared connection and call the patched sleep, which
        # flips _running to False before the main loop runs (flaky
        # test_purge_triggered). They also hit the network. main() joins the
        # notification consumer itself, so that one is left real.
        monkeypatch.setattr(adsbx_enricher, "start_background_enricher", lambda: None)
        monkeypatch.setattr(route_enricher, "start_background_enricher", lambda: None)
        monkeypatch.setattr(metrics_collector, "start_metrics_collector", lambda: None)
        yield
        collector._running = True  # always restore

    @staticmethod
    def _sleep_exit():
        from readsbstats import collector
        def fake_sleep(s):
            collector._running = False
        return fake_sleep

    def test_basic_run(self, monkeypatch):
        from readsbstats import collector, notifier
        conn = make_db()
        monkeypatch.setattr(database, "init_db", lambda: None)
        monkeypatch.setattr(database, "connect", lambda p=None: conn)
        monkeypatch.setattr(notifier, "start_command_listener", lambda p: None)
        poll_calls = []
        monkeypatch.setattr(collector, "_poll", lambda c: poll_calls.append(1))
        monkeypatch.setattr(collector, "_check_daily_summary", lambda c: None)
        monkeypatch.setattr(time, "sleep", self._sleep_exit())

        collector.main()
        assert poll_calls == [1]

    def test_main_leaves_no_background_threads(self, monkeypatch):
        # Regression: main() starts real enricher/metrics/notification threads.
        # Unstubbed, they outlived the test, shared its connection (connect is
        # monkeypatched) and called the patched sleep — flipping _running to
        # False before the main loop's first iteration, which made
        # test_purge_triggered flaky under load.
        from readsbstats import collector, notifier
        conn = make_db()
        monkeypatch.setattr(database, "init_db", lambda: None)
        monkeypatch.setattr(database, "connect", lambda p=None: conn)
        monkeypatch.setattr(notifier, "start_command_listener", lambda p: None)
        monkeypatch.setattr(collector, "_poll", lambda c: None)
        monkeypatch.setattr(collector, "_check_daily_summary", lambda c: None)
        monkeypatch.setattr(time, "sleep", self._sleep_exit())
        before = {t.ident for t in threading.enumerate()}

        collector.main()
        leaked = [t.name for t in threading.enumerate()
                  if t.ident not in before and t.is_alive()]
        assert leaked == []

    def test_poll_exception_is_swallowed(self, monkeypatch):
        from readsbstats import collector, notifier
        conn = make_db()
        monkeypatch.setattr(database, "init_db", lambda: None)
        monkeypatch.setattr(database, "connect", lambda p=None: conn)
        monkeypatch.setattr(notifier, "start_command_listener", lambda p: None)
        called = []

        def bad_poll(c):
            called.append(c)
            raise RuntimeError("poll error")

        monkeypatch.setattr(collector, "_poll", bad_poll)
        monkeypatch.setattr(collector, "_check_daily_summary", lambda c: None)
        monkeypatch.setattr(time, "sleep", self._sleep_exit())

        collector.main()  # must not raise
        assert called, "_poll was never reached - failure path not exercised"

    def test_telegram_enabled_starts_command_listener(self, monkeypatch):
        """With Telegram configured, startup must load the notified-set and
        start the command listener (skipped entirely when disabled)."""
        from readsbstats import collector, notifier
        conn = make_db()
        monkeypatch.setattr(database, "init_db", lambda: None)
        monkeypatch.setattr(database, "connect", lambda p=None: conn)
        monkeypatch.setattr(notifier, "telegram_enabled", lambda: True)
        loaded: list[str] = []
        monkeypatch.setattr(collector, "_load_notified",
                            lambda c: loaded.append("notified"))
        listener_paths: list[str] = []
        monkeypatch.setattr(notifier, "start_command_listener",
                            lambda p: listener_paths.append(p))
        monkeypatch.setattr(collector, "_poll", lambda c: None)
        monkeypatch.setattr(collector, "_check_daily_summary", lambda c: None)
        monkeypatch.setattr(time, "sleep", self._sleep_exit())

        collector.main()
        assert loaded == ["notified"]
        assert listener_paths == [config.DB_PATH]

    def test_clean_stop_leaves_active_flights_open(self, monkeypatch, caplog):
        """A2611-11: a clean stop must NOT close the open flights — they stay
        in active_flights (unfinalised) so the next start continues them."""
        import logging
        from readsbstats import collector, notifier

        class _KeepOpen:
            """Connection proxy: main() closes its connection at teardown,
            which would destroy the in-memory DB the test inspects."""
            def __init__(self, c):
                self._c = c
            def __getattr__(self, name):
                return getattr(self._c, name)
            def close(self):
                pass

        conn = make_db()
        for icao in ("aabbcc", "ddeeff"):
            fid = conn.execute(
                "INSERT INTO flights (icao_hex, first_seen, last_seen, total_positions,"
                " adsb_positions) VALUES (?, 1000, 1100, 5, 5)", (icao,)).lastrowid
            conn.execute("INSERT INTO active_flights (icao_hex, flight_id, last_seen)"
                         " VALUES (?,?,1100)", (icao, fid))
        conn.commit()
        monkeypatch.setattr(database, "init_db", lambda: None)
        monkeypatch.setattr(database, "connect", lambda p=None: _KeepOpen(conn))
        monkeypatch.setattr(notifier, "start_command_listener", lambda p: None)
        monkeypatch.setattr(collector, "_poll", lambda c: None)
        monkeypatch.setattr(collector, "_check_daily_summary", lambda c: None)
        monkeypatch.setattr(time, "sleep", self._sleep_exit())

        with caplog.at_level(logging.INFO, logger="collector"):
            collector.main()   # must not raise

        rows = conn.execute("SELECT icao_hex FROM active_flights ORDER BY icao_hex").fetchall()
        assert [r["icao_hex"] for r in rows] == ["aabbcc", "ddeeff"]
        assert conn.execute(
            "SELECT COUNT(*) FROM flights WHERE primary_source IS NOT NULL"
        ).fetchone()[0] == 0
        assert any("Leaving 2 active flight(s) open" in r.getMessage()
                   for r in caplog.records)
        conn.close()

    def test_main_records_rollups_live_start(self, monkeypatch):
        """A2611-38: main() marks the first live-flush day in meta, so the
        rollup backfill stops before it. Runs through a ``__getattr__`` proxy
        (no ``__enter__``), like the real teardown-safe connection wrapper."""
        from readsbstats import collector, notifier

        class _KeepOpen:
            def __init__(self, c):
                self._c = c
            def __getattr__(self, name):
                return getattr(self._c, name)
            def close(self):
                pass

        conn = make_db()
        monkeypatch.setattr(database, "init_db", lambda: None)
        monkeypatch.setattr(database, "connect", lambda p=None: _KeepOpen(conn))
        monkeypatch.setattr(notifier, "start_command_listener", lambda p: None)
        monkeypatch.setattr(collector, "_poll", lambda c: None)
        monkeypatch.setattr(collector, "_check_daily_summary", lambda c: None)
        monkeypatch.setattr(time, "sleep", self._sleep_exit())
        now = int(time.time())

        collector.main()

        row = conn.execute(
            "SELECT value FROM meta WHERE key = 'rollups_live_since_day'").fetchone()
        assert row is not None
        assert int(row[0]) in (now // 86400, now // 86400 + 1)
        conn.close()

    def test_consumer_stop_error_is_logged(self, monkeypatch, caplog):
        """A raising consumer stop during shutdown must be logged and must not
        prevent the rest of the teardown."""
        import logging
        from readsbstats import collector, notifier
        conn = make_db()
        monkeypatch.setattr(database, "init_db", lambda: None)
        monkeypatch.setattr(database, "connect", lambda p=None: conn)
        monkeypatch.setattr(notifier, "start_command_listener", lambda p: None)
        monkeypatch.setattr(collector, "_poll", lambda c: None)
        monkeypatch.setattr(collector, "_check_daily_summary", lambda c: None)
        monkeypatch.setattr(time, "sleep", self._sleep_exit())
        monkeypatch.setattr(collector, "stop_notification_consumer",
                            lambda timeout=5.0: (_ for _ in ()).throw(
                                RuntimeError("stop fail")))

        with caplog.at_level(logging.INFO, logger="collector"):
            collector.main()   # must not raise

        msgs = [r.getMessage() for r in caplog.records]
        assert any("Error stopping notification consumer" in m for m in msgs)
        assert any("Collector stopped" in m for m in msgs)

    def test_sentinel_unlink_failure_is_swallowed(self, monkeypatch, caplog):
        """A failing sentinel removal at clean shutdown must not crash main():
        teardown completes ("Collector stopped") and the DB connection closes."""
        import logging
        from readsbstats import collector, notifier

        class _FakeSentinel:
            def __init__(self):
                self.unlink_calls = []
            def exists(self):
                return False
            def touch(self):
                pass
            def unlink(self, missing_ok=False):
                self.unlink_calls.append(missing_ok)
                raise PermissionError("read-only fs")

        fake = _FakeSentinel()
        monkeypatch.setattr(collector, "_SENTINEL", fake)
        conn = make_db()
        monkeypatch.setattr(database, "init_db", lambda: None)
        monkeypatch.setattr(database, "connect", lambda p=None: conn)
        monkeypatch.setattr(notifier, "start_command_listener", lambda p: None)
        monkeypatch.setattr(collector, "_poll", lambda c: None)
        monkeypatch.setattr(collector, "_check_daily_summary", lambda c: None)
        monkeypatch.setattr(time, "sleep", self._sleep_exit())

        with caplog.at_level(logging.INFO, logger="collector"):
            collector.main()   # must not raise

        assert fake.unlink_calls == [True]
        assert any("Collector stopped" in r.getMessage() for r in caplog.records)
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")   # closed before the sentinel step failed

    def test_loop_reports_poll_results_to_the_watches(self, monkeypatch):
        """Failed poll → failed(), poll that wrote → committed(), poll without
        a write → neither (it proves nothing about the storage)."""
        from readsbstats import collector, notifier
        events = []

        class Recording:
            def failed(self, exc):
                events.append(f"failed: {exc}")

            def committed(self):
                events.append("committed")

        class Disk:
            def check(self):
                events.append("disk")

        def poll(conn, script=iter([OSError("full"), False, True])):
            step = next(script)
            if isinstance(step, Exception):
                raise step
            return step

        conn = make_db()
        monkeypatch.setattr(database, "init_db", lambda: None)
        monkeypatch.setattr(database, "connect", lambda p=None: conn)
        monkeypatch.setattr(notifier, "start_command_listener", lambda p: None)
        monkeypatch.setattr(collector, "_RecordingWatch", Recording)
        monkeypatch.setattr(collector, "_DiskWatch", Disk)
        monkeypatch.setattr(collector, "_poll", poll)
        monkeypatch.setattr(collector, "_check_daily_summary", lambda c: None)
        naps = []

        def sleep(sec):
            if threading.current_thread() is not threading.main_thread():
                return
            naps.append(sec)
            if len(naps) == 3:
                collector._running = False
        monkeypatch.setattr(collector, "_watchdog_loop", lambda: None)
        monkeypatch.setattr(database, "run_background_migrations", lambda: None)
        monkeypatch.setattr(time, "sleep", sleep)
        collector.main()
        assert events == ["failed: full", "disk", "disk", "committed", "disk"]

    def test_purge_triggered(self, monkeypatch):
        from readsbstats import collector, notifier
        conn = make_db()
        monkeypatch.setattr(database, "init_db", lambda: None)
        monkeypatch.setattr(database, "connect", lambda p=None: conn)
        monkeypatch.setattr(notifier, "start_command_listener", lambda p: None)
        monkeypatch.setattr(collector, "_poll", lambda c: None)
        monkeypatch.setattr(collector, "_check_daily_summary", lambda c: None)
        # Zero interval means purge always triggers
        monkeypatch.setattr(config, "PURGE_INTERVAL_SEC", 0)
        purge_calls = []
        monkeypatch.setattr(collector, "_purge", lambda c: purge_calls.append(1))
        monkeypatch.setattr(time, "sleep", self._sleep_exit())

        collector.main()
        assert purge_calls == [1]

    def test_purge_exception_is_swallowed(self, monkeypatch):
        from readsbstats import collector, notifier
        conn = make_db()
        monkeypatch.setattr(database, "init_db", lambda: None)
        monkeypatch.setattr(database, "connect", lambda p=None: conn)
        monkeypatch.setattr(notifier, "start_command_listener", lambda p: None)
        monkeypatch.setattr(collector, "_poll", lambda c: None)
        monkeypatch.setattr(collector, "_check_daily_summary", lambda c: None)
        monkeypatch.setattr(config, "PURGE_INTERVAL_SEC", 0)
        called = []

        def bad_purge(c):
            called.append(c)
            raise RuntimeError("purge error")

        monkeypatch.setattr(collector, "_purge", bad_purge)
        monkeypatch.setattr(time, "sleep", self._sleep_exit())

        collector.main()  # must not raise
        assert called, "_purge was never reached - failure path not exercised"


# ---------------------------------------------------------------------------
# A2611-11: open flights survive a clean stop
# ---------------------------------------------------------------------------

class TestRestartContinuity(_PollHarness):
    """After a restart (`_active` / dedupe state rebuilt by `_load_active`) an
    open flight continues: same flight row, no new-flight alerts."""

    @pytest.fixture(autouse=True)
    def gap(self, monkeypatch, setup):
        # Small gap so a "long" flight (> gap) can be built from near-now feed
        # times (expiry compares wall clock to last_seen).
        monkeypatch.setattr(config, "FLIGHT_GAP_SEC", 100)
        self.wl_calls = []
        from readsbstats import notifier
        monkeypatch.setattr(notifier, "notify_watchlist",
                            lambda *a: self.wl_calls.append(a))

    @staticmethod
    def _fix(hex_, lat, lon, **kw):
        return {"hex": hex_, "lat": lat, "lon": lon, "seen_pos": 0, **kw}

    def _restart(self):
        from readsbstats import collector
        collector._drain_notifications(timeout=2.0)
        collector._active.clear()
        collector._squawk_notified.clear()
        collector._load_active(self.conn)

    def test_flight_continues_across_restart(self):
        # The wall clock follows the feed (a feed `now` ahead of it is
        # distrusted) so the 180 s timeline is simulated, not waited for.
        t0 = time.time() - 10
        for i in range(3):          # 120 s long > gap(100), each step 60 s < gap
            self._poll([self._fix("aaaaaa", 52.0 + i * 0.001, 21.0)],
                       now=t0 + 60 * i, wall=t0 + 60 * i)
        fid = self._count("SELECT id FROM flights")
        assert self._count("SELECT total_positions FROM flights") == 3

        self._restart()
        self._poll([self._fix("aaaaaa", 52.004, 21.0)], now=t0 + 180, wall=t0 + 180)

        assert self._count("SELECT COUNT(*) FROM flights") == 1
        assert self._count("SELECT id FROM flights") == fid
        assert self._count("SELECT total_positions FROM flights") == 4
        assert self._count("SELECT flight_id FROM active_flights") == fid

    def test_no_watchlist_alert_for_continued_flight(self):
        self.conn.execute(
            "INSERT INTO watchlist (match_type, value, created_at) VALUES ('icao','aaaaaa',?)",
            (int(time.time()),))
        self.conn.commit()
        from readsbstats import collector
        t0 = time.time() - 10
        self._poll([self._fix("aaaaaa", 52.0, 21.0)], now=t0)
        collector._drain_notifications(timeout=2.0)
        assert len(self.wl_calls) == 1

        self._restart()
        self._poll([self._fix("aaaaaa", 52.001, 21.0)], now=t0 + 30)
        collector._drain_notifications(timeout=2.0)
        assert len(self.wl_calls) == 1          # no second alert

    def test_no_emergency_squawk_realert_after_restart(self):
        from readsbstats import collector
        t0 = time.time() - 10
        self._poll([self._fix("aaaaaa", 52.0, 21.0, squawk="7700")], now=t0)
        collector._drain_notifications(timeout=2.0)
        assert len(self.calls["sqk"]) == 1

        self._restart()
        self._poll([self._fix("aaaaaa", 52.001, 21.0, squawk="7700")], now=t0 + 30)
        collector._drain_notifications(timeout=2.0)
        assert len(self.calls["sqk"]) == 1      # not re-sent

    def _seed(self, icao, positions, ts):
        fid = self.conn.execute(
            "INSERT INTO flights (icao_hex, first_seen, last_seen, total_positions,"
            " adsb_positions, lat_min, lat_max, lon_min, lon_max)"
            " VALUES (?,?,?,?,?,52,52,21,21)",
            (icao, ts, ts + positions - 1, positions, positions)).lastrowid
        for i in range(positions):
            insert_position(self.conn, fid, ts + i, lat=52.0 + i * 0.001, lon=21.0)
        self.conn.execute("INSERT INTO active_flights VALUES (?,?,?)", (icao, fid, ts))
        self.conn.commit()
        return fid

    def test_long_stop_closes_restored_flights_on_first_poll(self):
        from readsbstats import collector
        old = int(time.time()) - config.FLIGHT_GAP_SEC - 500
        keep = self._seed("aaaaaa", 3, old)
        stub = self._seed("a12345", 1, old)
        collector._load_active(self.conn)
        assert set(collector._active) == {"aaaaaa", "a12345"}

        self._poll([])

        assert collector._active == {}
        assert self._count("SELECT COUNT(*) FROM active_flights") == 0
        assert self._count(
            "SELECT COUNT(*) FROM flights WHERE id = ? AND primary_source IS NOT NULL",
            keep) == 1
        assert self._count("SELECT COUNT(*) FROM flights WHERE id = ?", stub) == 0
        # the deleted stub's fix is not in the rollups (hold rebuilt on load)
        assert self._count("SELECT COUNT(*) FROM grid_daily") == 0


# ---------------------------------------------------------------------------
# A2611-R14: a wall-clock step backwards must not wedge open flights
# ---------------------------------------------------------------------------

class TestClockStepBack(_PollHarness):
    """`_active` stamps are in the future after NTP steps the clock back: the
    strict `pos_ts < last_pos_ts` skip would drop every real fix and the
    expiry loop would see a negative age. The poll closes flights stamped
    further ahead than `_CLOCK_STEP_BACK_TOL_SEC`."""

    @staticmethod
    def _fix(hex_, lat, lon, **kw):
        return {"hex": hex_, "lat": lat, "lon": lon, "seen_pos": 0, **kw}

    def _warns(self, caplog):
        return [r for r in caplog.records if "ahead of the wall clock" in r.getMessage()]

    def _seed(self, icao, positions, ts):
        fid = self.conn.execute(
            "INSERT INTO flights (icao_hex, first_seen, last_seen, total_positions,"
            " adsb_positions, lat_min, lat_max, lon_min, lon_max)"
            " VALUES (?,?,?,?,?,52,52,21,21)",
            (icao, ts, ts + positions - 1, positions, positions)).lastrowid
        for i in range(positions):
            insert_position(self.conn, fid, ts + i, lat=52.0 + i * 0.001, lon=21.0)
        self.conn.execute("INSERT INTO active_flights VALUES (?,?,?)", (icao, fid, ts))
        self.conn.commit()
        return fid

    def _fly(self, t0, n=3):
        for i in range(n):
            self._poll([self._fix("aaaaaa", 52.0 + i * 0.001, 21.0)],
                       now=t0 + 5 * i, wall=t0 + 5 * i)
        return self._count("SELECT id FROM flights")

    def test_step_back_closes_old_flight_and_records_new_fix(self):
        from readsbstats import collector
        t0 = int(time.time())
        old = self._fly(t0)
        assert collector._active["aaaaaa"]["flight_id"] == old

        stepped = t0 + 10 - 1000          # clock stepped back 1000 s
        self._poll([self._fix("aaaaaa", 52.01, 21.0)], now=stepped, wall=stepped)

        assert collector._active["aaaaaa"]["flight_id"] != old
        new = collector._active["aaaaaa"]["flight_id"]
        assert self._count("SELECT COUNT(*) FROM flights") == 2
        assert self._count("SELECT COUNT(*) FROM flights WHERE id = ? "
                           "AND primary_source IS NOT NULL", old) == 1
        assert self._count("SELECT COUNT(*) FROM active_flights WHERE flight_id = ?",
                           old) == 0
        assert self._count("SELECT COUNT(*) FROM positions WHERE flight_id = ?", new) >= 1
        # accepted: the closed flight keeps its future last_seen
        assert self._count("SELECT last_seen FROM flights WHERE id = ?", old) == t0 + 10

    def test_restored_future_flight_is_closed_by_first_poll(self):
        from readsbstats import collector
        wall = int(time.time())
        old = self._seed("aaaaaa", 3, wall + 1000)
        collector._load_active(self.conn)
        assert collector._active["aaaaaa"]["flight_id"] == old

        self._poll([self._fix("aaaaaa", 52.01, 21.0)], now=wall, wall=wall)

        new = collector._active["aaaaaa"]["flight_id"]
        assert new != old
        assert self._count("SELECT COUNT(*) FROM active_flights WHERE flight_id = ?",
                           old) == 0
        assert self._count("SELECT COUNT(*) FROM flights WHERE id = ? "
                           "AND primary_source IS NOT NULL", old) == 1
        assert self._count("SELECT COUNT(*) FROM positions WHERE flight_id = ?", new) == 1

    def test_small_step_back_keeps_the_flight(self):
        from readsbstats import collector
        t0 = int(time.time())
        fid = self._fly(t0)
        # 60 s step back: inside the tolerance, the fix is dropped but the
        # flight stays open and continues once the clock passes its stamp
        self._poll([self._fix("aaaaaa", 52.01, 21.0)], now=t0 + 10 - 60, wall=t0 + 10 - 60)
        assert collector._active["aaaaaa"]["flight_id"] == fid
        assert self._count("SELECT COUNT(*) FROM active_flights WHERE flight_id = ?",
                           fid) == 1
        self._poll([self._fix("aaaaaa", 52.003, 21.0)], now=t0 + 15, wall=t0 + 15)
        assert collector._active["aaaaaa"]["flight_id"] == fid
        assert self._count("SELECT COUNT(*) FROM flights") == 1
        assert self._count("SELECT total_positions FROM flights") == 4

    def test_tolerance_never_fights_the_feed_now_guard(self):
        from readsbstats import collector
        # A stored stamp can legitimately be up to an earlier wall reading +
        # _FEED_NOW_FUTURE_TOL_SEC; closing below that would split healthy flights.
        assert collector._CLOCK_STEP_BACK_TOL_SEC >= collector._FEED_NOW_FUTURE_TOL_SEC

    def test_failed_close_stays_open_and_is_not_reported_closed(self, caplog, monkeypatch):
        import logging
        from readsbstats import collector
        caplog.set_level(logging.WARNING, logger=collector.log.name)
        t0 = int(time.time())
        old = self._fly(t0)

        def boom(conn, icao):
            raise sqlite3.IntegrityError("simulated close failure")

        monkeypatch.setattr(collector, "_close_flight", boom)
        stepped = t0 + 10 - 1000
        self._poll([self._fix("aaaaaa", 52.01, 21.0)], now=stepped, wall=stepped)
        # Close failed: the flight stays open (retried next poll), and the
        # step-back warning does not claim it was closed.
        assert collector._active["aaaaaa"]["flight_id"] == old
        assert self._count("SELECT COUNT(*) FROM active_flights WHERE flight_id = ?",
                           old) == 1
        assert self._warns(caplog) == []

    def test_warning_logged_once_per_affected_poll(self, caplog):
        import logging
        from readsbstats import collector
        caplog.set_level(logging.WARNING, logger=collector.log.name)
        t0 = int(time.time())
        self._fly(t0)
        assert self._warns(caplog) == []          # normal polls: silent

        stepped = t0 + 10 - 1000
        self._poll([self._fix("aaaaaa", 52.01, 21.0),
                    self._fix("bbbbbb", 52.5, 21.5)], now=stepped, wall=stepped)
        assert len(self._warns(caplog)) == 1
        self._poll([self._fix("aaaaaa", 52.011, 21.0)],
                   now=stepped + 5, wall=stepped + 5)
        assert len(self._warns(caplog)) == 1      # nothing left ahead


# ---------------------------------------------------------------------------
# Watchlist matching — _poll integration
# ---------------------------------------------------------------------------

class TestWatchlistAlerts:
    @pytest.fixture(autouse=True)
    def setup(self, monkeypatch, tmp_path):
        _reset_collector_state()
        enrichment.clear_cache()
        self.conn = make_db()
        self.json_path = tmp_path / "aircraft.json"
        monkeypatch.setattr("readsbstats.config.AIRCRAFT_JSON", str(self.json_path))
        monkeypatch.setattr("readsbstats.collector.config", config)
        # Enable Telegram for watchlist notification tests
        monkeypatch.setattr(config, "TELEGRAM_TOKEN", "tok")
        monkeypatch.setattr(config, "TELEGRAM_CHAT_ID", "123")
        from readsbstats import notifier
        monkeypatch.setattr(notifier, "notify_military",    lambda *a: None)
        monkeypatch.setattr(notifier, "notify_interesting", lambda *a: None)
        monkeypatch.setattr(notifier, "notify_squawk",      lambda *a: None)
        monkeypatch.setattr(notifier, "notify_anonymous",   lambda *a: None)
        self.wl_calls = []
        monkeypatch.setattr(notifier, "notify_watchlist",
                            lambda *a: self.wl_calls.append(a))
        yield
        self.conn.close()

    def _write_json(self, aircraft, now=None):
        self.json_path.write_text(json.dumps(
            {"now": now or time.time(), "aircraft": aircraft}
        ))

    def _add_watchlist(self, match_type, value, label=None):
        self.conn.execute(
            "INSERT INTO watchlist (match_type, value, label, created_at) VALUES (?,?,?,?)",
            (match_type, value.lower(), label, int(time.time())),
        )
        self.conn.commit()

    def _poll_and_join(self):
        from readsbstats import collector
        from readsbstats.collector import _poll
        _poll(self.conn)
        if collector._consumer_thread:
            collector._drain_notifications(timeout=2.0)

    def test_icao_match_fires_alert(self):
        self._add_watchlist("icao", "aabbcc")
        self._write_json([{"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0}])
        self._poll_and_join()
        assert len(self.wl_calls) == 1
        assert self.wl_calls[0][0] == "aabbcc"

    def test_registration_match_fires_alert(self):
        self._add_watchlist("registration", "sp-lrf")
        self.conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration) VALUES ('aabbcc', 'SP-LRF')"
        )
        self.conn.commit()
        self._write_json([{"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0}])
        self._poll_and_join()
        assert len(self.wl_calls) == 1

    def test_callsign_prefix_match_fires_alert(self):
        self._add_watchlist("callsign_prefix", "lot")
        self._write_json([
            {"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0, "flight": "LOT123"}
        ])
        self._poll_and_join()
        assert len(self.wl_calls) == 1

    def test_no_match_does_not_fire(self):
        from readsbstats.collector import _poll
        self._add_watchlist("icao", "111111")
        self._write_json([{"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0}])
        _poll(self.conn)  # no thread started — nothing to join
        assert len(self.wl_calls) == 0

    def test_no_duplicate_alert_same_flight(self):
        """Second poll for the same open flight must not re-trigger the alert."""
        self._add_watchlist("icao", "aabbcc")
        now = time.time()
        self._write_json([{"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0}], now)
        self._poll_and_join()
        # Write a second position within the same flight (no gap)
        self.json_path.write_text(json.dumps({
            "now": now + 5,
            "aircraft": [{"hex": "aabbcc", "lat": 52.1, "lon": 21.1, "seen_pos": 0}],
        }))
        from readsbstats.collector import _poll
        _poll(self.conn)  # no new notification → no thread started
        assert len(self.wl_calls) == 1  # still only one alert

    def _fly(self, *samples, step=5):
        """One poll per sample dict, all of the same aircraft, plausible moves."""
        now = time.time() - 60
        for i, extra in enumerate(samples):
            if callable(extra):
                extra()
                extra = {}
            self._write_json([{"hex": "aabbcc", "lat": 52.0 + i * 0.005, "lon": 21.0,
                               "seen_pos": 0, **extra}], now + i * step)
            os.utime(self.json_path, (now + i, now + i))    # always a new mtime
            self._poll_and_join()
        assert self.conn.execute(
            "SELECT total_positions FROM flights").fetchone()[0] == len(samples)

    @pytest.mark.parametrize("entry, late", [
        (("callsign_prefix", "lot"), {"flight": "LOT123"}),
        (("registration", "sp-lrf"), {"r": "SP-LRF"}),
    ])
    def test_match_known_only_later_alerts_once(self, entry, late):
        """The first position often has no callsign yet."""
        self._add_watchlist(*entry)
        self._fly({}, {}, late, late, {}, late)
        assert len(self.wl_calls) == 1

    def test_entry_added_while_in_view_alerts_once(self):
        self._fly({}, lambda: self._add_watchlist("icao", "aabbcc"), {}, {})
        assert len(self.wl_calls) == 1

    def test_second_matching_entry_is_silent_for_the_same_flight(self):
        self._add_watchlist("icao", "aabbcc", label="first")
        self._add_watchlist("callsign_prefix", "lot", label="second")
        self._fly({}, {"flight": "LOT123"}, {"flight": "LOT123"})
        assert [c[6] for c in self.wl_calls] == ["first"]

    def test_undone_alert_is_sent_by_the_next_poll(self, monkeypatch):
        """The alert of a rolled-back sample must not count as sent."""
        from readsbstats import collector
        self._add_watchlist("callsign_prefix", "lot")
        orig = collector._ingest_aircraft

        def late_fail(*a):
            orig(*a)
            raise ValueError("late failure")
        self._fly({})
        self._write_json([{"hex": "aabbcc", "lat": 52.001, "lon": 21.0,
                           "seen_pos": 0, "flight": "LOT123"}])
        collector._last_mtime = 0.0
        monkeypatch.setattr(collector, "_ingest_aircraft", late_fail)
        self._poll_and_join()
        assert self.wl_calls == []
        monkeypatch.setattr(collector, "_ingest_aircraft", orig)
        collector._last_mtime = 0.0
        self._poll_and_join()
        assert len(self.wl_calls) == 1

    @pytest.mark.parametrize("before, after, alerts", [
        ({"flight": "LOT123"}, {"flight": "LOT123"}, 1),    # alerted before the restart
        ({}, {"flight": "LOT123"}, 1),                      # known only after it
        ({"r": "SP-LRF"}, {"r": "SP-LRF"}, 1),
    ])
    def test_restart_neither_repeats_nor_loses_an_alert(self, before, after, alerts):
        from readsbstats import collector
        self._add_watchlist("callsign_prefix", "lot")
        self._add_watchlist("registration", "sp-lrf")

        def restart():
            collector._active.clear()
            collector._load_active(self.conn)
        self._fly(before, restart, after, after)
        assert len(self.wl_calls) == alerts

    def test_label_passed_to_notify(self):
        self._add_watchlist("icao", "aabbcc", label="Neighbour's plane")
        self._write_json([{"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0}])
        self._poll_and_join()
        # notify_watchlist(icao, reg, callsign, type_desc, aircraft_type, dist, label, flight_id)
        assert self.wl_calls[0][6] == "Neighbour's plane"

    def _add_raw_watchlist(self, match_type, value):
        """Insert a value as stored by an older version (no normalisation)."""
        self.conn.execute(
            "INSERT INTO watchlist (match_type, value, label, created_at) VALUES (?,?,?,?)",
            (match_type, value, None, int(time.time())),
        )
        self.conn.commit()

    def test_legacy_unnormalised_value_still_matches(self):
        """A26-FU-1: a stored value with case/whitespace drift matches."""
        self._add_raw_watchlist("registration", "  SP-LRF ")
        self._write_json([{"hex": "aabbcc", "lat": 52.0, "lon": 21.0,
                           "seen_pos": 0, "r": "SP-LRF"}])
        self._poll_and_join()
        assert len(self.wl_calls) == 1

    def test_feed_registration_with_whitespace_matches(self):
        """A26-FU-1: the aircraft side is normalised like the stored side."""
        self._add_watchlist("registration", "sp-lrf")
        self._write_json([{"hex": "aabbcc", "lat": 52.0, "lon": 21.0,
                           "seen_pos": 0, "r": "SP-LRF "}])
        self._poll_and_join()
        assert len(self.wl_calls) == 1

    def test_invalid_stored_value_is_skipped(self):
        """A26-FU-1: an empty callsign prefix used to match every flight;
        invalid rows are skipped and later valid rows still match."""
        from readsbstats import collector
        self._add_raw_watchlist("callsign_prefix", "")
        self._add_raw_watchlist("registration", "a<b")
        self._write_json([
            {"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0,
             "flight": "LOT123", "r": "A<B"},
            {"hex": "ddeeff", "lat": 52.0, "lon": 21.0, "seen_pos": 0, "flight": "WZZ1"},
        ])
        self._add_watchlist("icao", "ddeeff")
        self._poll_and_join()
        collector._drain_notifications(timeout=2.0)
        assert [c[0] for c in self.wl_calls] == ["ddeeff"]

    def test_skipped_row_logged_once(self, caplog):
        """A skipped row is logged once per process, not on every poll."""
        from readsbstats.collector import _poll
        self._add_raw_watchlist("callsign_prefix", "")
        self._write_json([{"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0}])
        with caplog.at_level("WARNING", logger="collector"):
            _poll(self.conn)
            self._write_json([{"hex": "aabbcc", "lat": 52.0, "lon": 21.0,
                               "seen_pos": 0}], time.time() + 5)
            _poll(self.conn)
        skipped = [r for r in caplog.records if "Watchlist entry skipped" in r.getMessage()]
        assert len(skipped) == 1
        assert "callsign_prefix" in skipped[0].getMessage()

    def test_empty_watchlist_no_alert(self):
        from readsbstats.collector import _poll
        self._write_json([{"hex": "aabbcc", "lat": 52.0, "lon": 21.0, "seen_pos": 0}])
        _poll(self.conn)  # no watchlist match → no thread started
        assert len(self.wl_calls) == 0


# ---------------------------------------------------------------------------
# Notification queue / consumer
# ---------------------------------------------------------------------------

class TestNotificationConsumer:
    @pytest.fixture(autouse=True)
    def setup(self, monkeypatch):
        _reset_collector_state()
        from readsbstats import collector, notifier
        # Drain any leftover queue items from earlier tests (defensive).
        collector._drain_notifications(timeout=0.1)
        # Re-prime telegram state.
        monkeypatch.setattr(config, "TELEGRAM_TOKEN", "tok")
        monkeypatch.setattr(config, "TELEGRAM_CHAT_ID", "123")
        # Stub notify_* so we observe dispatch order.
        self.calls: list = []
        monkeypatch.setattr(notifier, "notify_military",
                            lambda *a: self.calls.append(("mil", a)))
        monkeypatch.setattr(notifier, "notify_squawk",
                            lambda *a: self.calls.append(("sqk", a)))
        yield

    def test_consumer_dispatches_in_fifo_order(self):
        from readsbstats import collector
        collector.start_notification_consumer()
        collector._notification_queue.put(
            ("mil", "aabbcc", "REG1", None, "Type1", "T1", 100.0),
        )
        collector._notification_queue.put(
            ("sqk", "ddeeff", "REG2", None, "7700", 50.0),
        )
        collector._drain_notifications(timeout=1.0)
        assert [c[0] for c in self.calls] == ["mil", "sqk"]

    def test_consumer_survives_dispatch_exception(self, monkeypatch):
        from readsbstats import collector, notifier
        # First call raises; second must still be processed.
        boom_called = []
        def boom(*a):
            boom_called.append(a)
            raise RuntimeError("simulated dispatch error")
        monkeypatch.setattr(notifier, "notify_military", boom)
        ok_called = []
        monkeypatch.setattr(notifier, "notify_squawk",
                            lambda *a: ok_called.append(a))

        collector.start_notification_consumer()
        collector._notification_queue.put(
            ("mil", "aabbcc", "REG1", None, "T", "T1", 100.0),
        )
        collector._notification_queue.put(
            ("sqk", "ddeeff", "REG2", None, "7700", 50.0),
        )
        collector._drain_notifications(timeout=1.0)
        assert len(boom_called) == 1
        assert len(ok_called) == 1

    def test_consumer_logs_dispatch_exception_and_keeps_draining(self, monkeypatch, caplog):
        """A raising notify_* dispatch must be LOGGED (collector.py ~:618
        `log.exception("Notification dispatch error")`), not swallowed
        silently — the log line is the only thing that surfaces a dropped
        Telegram alert in journalctl. The sibling
        test_consumer_survives_dispatch_exception proves the thread keeps
        draining; this one asserts the error is actually observable AND that
        the second item is still processed (thread stayed alive)."""
        import logging
        from readsbstats import collector, notifier

        def boom(*a):
            raise RuntimeError("simulated dispatch error")
        monkeypatch.setattr(notifier, "notify_military", boom)
        ok_called = []
        monkeypatch.setattr(notifier, "notify_squawk",
                            lambda *a: ok_called.append(a))

        with caplog.at_level(logging.ERROR, logger="collector"):
            collector.start_notification_consumer()
            collector._notification_queue.put(
                ("mil", "aabbcc", "REG1", None, "T", "T1", 100.0),
            )
            collector._notification_queue.put(
                ("sqk", "ddeeff", "REG2", None, "7700", 50.0),
            )
            collector._drain_notifications(timeout=1.0)

        # The raising dispatch was logged (visible in journalctl, not dropped).
        err_records = [
            rec for rec in caplog.records
            if "Notification dispatch error" in rec.message
        ]
        assert err_records, "raising dispatch must be logged"
        # log.exception → record carries the traceback for the original error.
        assert err_records[0].exc_info is not None
        # …and the consumer kept draining: the second item was still processed.
        assert len(ok_called) == 1

    def test_start_notification_consumer_is_idempotent(self):
        from readsbstats import collector
        t1 = collector.start_notification_consumer()
        t2 = collector.start_notification_consumer()
        assert t1 is t2
        assert t1.daemon is True
        assert t1.name == "tg-dispatch"

    def test_consumer_tolerates_handler_deleting_thread_local_conn(self, monkeypatch):
        """The consumer's finally must survive the shared thread-local
        connection attribute having been removed mid-run (AttributeError →
        pass) and still close the connection. Runs the consumer
        synchronously: a None sentinel pre-queued after the poison item
        makes it return without a thread."""
        from readsbstats import collector, notifier
        # Ensure no background consumer thread can steal the queued items.
        collector.stop_notification_consumer(timeout=2.0)

        real_conn = make_db()
        closed = []

        class ClosingConn:
            def close(self):
                closed.append(True)
                real_conn.close()

            def __getattr__(self, name):
                return getattr(real_conn, name)

        monkeypatch.setattr(config, "DB_PATH", "unused-path.db")
        monkeypatch.setattr(database, "connect", lambda *a, **k: ClosingConn())
        monkeypatch.setattr(collector, "_dispatch_one",
                            lambda item: delattr(notifier._thread_local, "conn"))
        collector._notification_queue.put(("mil", "x", None, None, None, None, 1.0))
        collector._notification_queue.put(None)

        collector._notification_consumer()     # must not raise

        assert closed == [True]
        assert not hasattr(notifier._thread_local, "conn")

    def test_drain_returns_when_queue_empty(self):
        from readsbstats import collector
        # No work enqueued — drain must return immediately within timeout.
        collector._drain_notifications(timeout=0.5)
        assert collector._notification_queue.unfinished_tasks == 0

    def test_stop_notification_consumer_drains_pending_before_join(self):
        """Audit-12 #145 — on shutdown, queued items must be dispatched
        BEFORE the consumer thread is joined. Previously the consumer was
        a daemon thread that the interpreter killed abruptly, so any
        alerts queued in the last poll cycle were silently dropped."""
        from readsbstats import collector
        collector.start_notification_consumer()

        # Enqueue work and immediately ask for shutdown — the helper must
        # drain the queue first, then stop the consumer.
        collector._notification_queue.put(
            ("mil", "aabbcc", "REG1", None, "Type1", "T1", 100.0),
        )
        collector._notification_queue.put(
            ("sqk", "ddeeff", "REG2", None, "7700", 50.0),
        )

        collector.stop_notification_consumer(timeout=2.0)

        # All items processed (FIFO):
        assert [c[0] for c in self.calls] == ["mil", "sqk"]
        # Thread has exited:
        assert collector._consumer_thread is None or not collector._consumer_thread.is_alive()
        # Queue is fully drained:
        assert collector._notification_queue.unfinished_tasks == 0

    def test_stop_notification_consumer_is_noop_when_not_started(self):
        from readsbstats import collector
        # Ensure no thread is alive at entry
        if collector._consumer_thread is not None:
            collector._notification_queue.put(None)
            collector._consumer_thread.join(timeout=1.0)
            collector._consumer_thread = None
        # Must not raise
        collector.stop_notification_consumer(timeout=0.5)


# ---------------------------------------------------------------------------
# Consumer thread reuses one sqlite connection
# ---------------------------------------------------------------------------

class TestConsumerSqliteReuse:
    @pytest.fixture(autouse=True)
    def setup(self, monkeypatch, tmp_path):
        _reset_collector_state()
        from readsbstats import collector, notifier
        # Stop any previously started consumer so we can start a fresh one
        # against our test DB path.
        if collector._consumer_thread and collector._consumer_thread.is_alive():
            collector._notification_queue.put(None)  # sentinel → exits
            collector._consumer_thread.join(timeout=1.0)
            collector._consumer_thread = None

        db_path = str(tmp_path / "consumer.db")
        database.init_db(db_path)
        monkeypatch.setattr(config, "DB_PATH", db_path)
        monkeypatch.setattr(config, "TELEGRAM_TOKEN", "tok")
        monkeypatch.setattr(config, "TELEGRAM_CHAT_ID", "123")

        # Stub Telegram-sending so we don't make network calls.
        monkeypatch.setattr(notifier, "notify_military",
                            lambda *a, **kw: None)
        yield
        # Tear down the consumer cleanly so it doesn't leak into other tests.
        if collector._consumer_thread and collector._consumer_thread.is_alive():
            collector._notification_queue.put(None)
            collector._consumer_thread.join(timeout=1.0)
            collector._consumer_thread = None

    def test_consumer_opens_one_connection_for_its_lifetime(self, monkeypatch):
        """Spawning the consumer should call database.connect() exactly once;
        subsequent alerts must reuse the same connection via the thread-local."""
        from readsbstats import collector, notifier

        connect_calls = []
        real_connect = database.connect
        def counting_connect(path=None):
            connect_calls.append(path)
            return real_connect(path)
        monkeypatch.setattr(database, "connect", counting_connect)

        # Capture thread-local state inside the consumer (the main thread
        # can't see it directly).
        observed = {"conn_set_in_consumer": False}
        orig_notify = notifier.notify_military
        def watching_notify(*a, **kw):
            if getattr(notifier._thread_local, "conn", None) is not None:
                observed["conn_set_in_consumer"] = True
            return orig_notify(*a, **kw)
        monkeypatch.setattr(notifier, "notify_military", watching_notify)

        collector.start_notification_consumer()
        # Enqueue two alerts; each one would have opened its own connection
        # under the old code path.
        for _ in range(2):
            collector._notification_queue.put(
                ("mil", "aabbcc", "REG", None, "T", "T1", 100.0),
            )
        collector._drain_notifications(timeout=2.0)
        # Exactly one connect call from the consumer; tests that pre-init the
        # DB above use the unpatched connect.
        assert len(connect_calls) == 1
        # Inside the consumer thread, the thread-local must be populated when
        # a dispatched alert runs.
        assert observed["conn_set_in_consumer"] is True


# ---------------------------------------------------------------------------
# PERF-3 — notification queue is bounded; hot-path enqueue sheds load
# ---------------------------------------------------------------------------

class TestNotificationQueueBounded:
    """The dispatch queue must be bounded so a slow Telegram/CDN during a
    burst can't grow it without limit (the consumer does DB lookups + up to
    10 MB photo downloads per item). The hot-path producer in `_poll` must
    never block on a full queue — a blocking put would stall the systemd
    watchdog — so it drops the item and logs a warning instead."""

    @pytest.fixture(autouse=True)
    def setup(self, monkeypatch):
        _reset_collector_state()
        from readsbstats import collector
        import queue as _queue
        # Capture the REAL module-level bound before swapping, so
        # test_queue_is_bounded asserts against the production default rather
        # than this fixture's replacement.
        self.real_maxsize = collector._notification_queue.maxsize
        # Use a fresh bounded queue per test so filling it can't poison other
        # tests; monkeypatch auto-restores the module global on teardown.
        # Hardcode the bound under test (not derived from the global, which is
        # still unbounded in the RED phase — deriving 0 would make .full() loop
        # forever below).
        self._q = _queue.Queue(maxsize=500)
        monkeypatch.setattr(collector, "_notification_queue", self._q)
        yield

    def test_queue_is_bounded(self):
        # A bound large enough that normal bursts never hit it, but finite.
        # Asserts the production module-level default (captured pre-swap).
        assert self.real_maxsize == 500

    def test_hot_path_enqueue_drops_and_warns_when_full(self, caplog):
        """Fill the queue to maxsize, then the next hot-path enqueue must NOT
        raise (no blocking, no crash) and MUST log a drop — backpressure sheds
        load and the service keeps running."""
        import logging
        from readsbstats import collector
        item = ("mil", "aabbcc", "REG1", None, "Type1", "T1", 100.0)
        # Saturate the queue.
        while not self._q.full():
            self._q.put_nowait(item)
        assert self._q.full()
        assert self._q.qsize() == 500

        with caplog.at_level(logging.WARNING, logger="collector"):
            # Must return normally (sheds load) rather than block or raise.
            collector._enqueue_alert(item)

        # The over-limit item was dropped, not enqueued.
        assert self._q.qsize() == 500
        assert any(
            "notification queue full" in rec.getMessage().lower()
            for rec in caplog.records
        ), "a dropped hot-path alert must be logged at WARNING"

    def test_hot_path_enqueue_succeeds_with_room(self):
        """With capacity available the hot-path enqueue stores the item."""
        from readsbstats import collector
        item = ("sqk", "ddeeff", "REG2", None, "7700", 50.0)
        collector._enqueue_alert(item)
        assert self._q.qsize() == 1
        assert self._q.get_nowait() == item
