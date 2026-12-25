"""Outages the collector must survive and report: no feed, no Telegram, a
database that refuses writes, a disk that fills up (A2612-52, -53, -55)."""
from __future__ import annotations

import datetime
import logging
import queue
import sqlite3
import threading
import time
import types

import pytest

from readsbstats import collector, config, notifier
from tests.test_collector import _PollHarness

GB = 1024 ** 3


class TestNoFeed(_PollHarness):
    _FIX = {"hex": "aaaaaa", "lat": 52.0, "lon": 21.0, "seen_pos": 0}

    def _open(self):
        return {r[0] for r in self.conn.execute("SELECT icao_hex FROM active_flights")}

    def _two_fix_flight(self):
        now = time.time() - 10
        self._poll([self._FIX], now=now)
        self._poll([self._FIX | {"lat": 52.001}], now=now + 5)

    @pytest.mark.parametrize("feed", ["missing", "unchanged", "broken", "wrong shape"])
    def test_flights_still_end(self, monkeypatch, feed):
        self._two_fix_flight()
        if feed == "missing":
            self.json_path.unlink()
        elif feed == "broken":
            self.json_path.write_bytes(b"\xff\xfe{")
            collector._last_mtime = 0.0
        elif feed == "wrong shape":
            self.json_path.write_text("[]")
            collector._last_mtime = 0.0

        assert collector._poll(self.conn) is False      # nothing due yet
        assert self._open() == {"aaaaaa"}

        later = time.time() + config.FLIGHT_GAP_SEC + 60
        monkeypatch.setattr(collector.time, "time", lambda: later)
        assert collector._poll(self.conn) is True
        assert self._open() == set() and collector._active == {}
        assert self._count("SELECT primary_source IS NOT NULL FROM flights") == 1

    def test_failed_close_without_a_feed_keeps_the_state(self, monkeypatch):
        self._two_fix_flight()
        self.json_path.unlink()
        before = {k: dict(v) for k, v in collector._active.items()}
        later = time.time() + config.FLIGHT_GAP_SEC + 60
        monkeypatch.setattr(collector.time, "time", lambda: later)
        self._boom_flush(monkeypatch)
        with pytest.raises(RuntimeError):
            collector._poll(self.conn)
        assert collector._active == before
        assert self._open() == {"aaaaaa"}

    def test_poll_reports_whether_it_wrote(self):
        assert self._poll_result([self._FIX]) is True
        assert collector._poll(self.conn) is False      # same snapshot
        collector._last_mtime = 0.0
        assert self._poll_result([]) is False           # empty sky, nothing written

    def test_flight_ahead_of_the_clock_is_closed_without_a_feed(self):
        self._two_fix_flight()
        self.json_path.unlink()
        for key in ("last_seen", "last_pos_ts"):
            collector._active["aaaaaa"][key] += 3600    # the clock stepped back
        assert collector._poll(self.conn) is True
        assert self._open() == set()

    def _poll_result(self, aircraft):
        import json
        self.json_path.write_text(json.dumps({"now": time.time(), "aircraft": aircraft}))
        return collector._poll(self.conn)

    def test_missing_file_is_logged_once_and_on_return(self, caplog):
        self._two_fix_flight()
        self.json_path.unlink()
        with caplog.at_level(logging.INFO, logger="collector"):
            for _ in range(5):
                collector._poll(self.conn)
            self._poll([self._FIX])
        lines = [r.getMessage() for r in caplog.records if "aircraft.json" in r.getMessage()]
        assert len(lines) == 2
        assert "cannot be read" in lines[0] and "over after" in lines[1]

    def test_frozen_file_is_reported_after_a_minute(self, monkeypatch, caplog):
        self._two_fix_flight()
        real = time.monotonic
        offset = [0.0]
        monkeypatch.setattr(collector.time, "monotonic", lambda: real() + offset[0])
        with caplog.at_level(logging.INFO, logger="collector"):
            offset[0] = 50
            collector._poll(self.conn)
            assert not caplog.records       # normal between two readsb writes
            offset[0] = 70
            collector._poll(self.conn)
            collector._poll(self.conn)
        lines = [r.getMessage() for r in caplog.records]
        assert len(lines) == 1 and "not being updated" in lines[0]


@pytest.fixture
def dispatch(monkeypatch):
    """A private queue, short retry delays, and a scripted Telegram: `results`
    are returned in turn (True once used up); `sent` records every text."""
    q = queue.Queue(maxsize=500)
    monkeypatch.setattr(collector, "_notification_queue", q)
    monkeypatch.setattr(collector, "_RETRY_DELAYS_SEC", (0.05, 0.05, 0.05))
    monkeypatch.setattr(config, "DB_PATH", "")
    monkeypatch.setattr(config, "TELEGRAM_PHOTOS", False)
    ns = types.SimpleNamespace(q=q, sent=[], times=[], results=[])

    def send(text):
        ns.sent.append(text)
        ns.times.append(time.monotonic())
        return ns.results.pop(0) if ns.results else True
    monkeypatch.setattr(notifier, "_send", send)

    def run(*items, settle=0.0):
        t = threading.Thread(target=collector._notification_consumer, daemon=True)
        t.start()
        for item in items:
            q.put(item)
        deadline = time.monotonic() + 3
        while ns.results and time.monotonic() < deadline:
            time.sleep(0.005)
        time.sleep(0.03 + settle)
        q.put(None)
        t.join(3)
        assert not t.is_alive()
    ns.run = run
    return ns


SQUAWK = ("sqk", "aabbcc", "SP-ABC", "LOT1", "7700", 10.0)


class TestRetries:
    def test_failed_alert_is_sent_again_with_its_time(self, dispatch):
        dispatch.results = [notifier.RetryLater(), notifier.RetryLater(), True]
        before = datetime.datetime.now()
        dispatch.run(SQUAWK)
        first, *retries = dispatch.sent
        assert len(retries) == 2
        assert "Delayed" not in first
        for text in retries:
            note, body = text.split("\n", 1)
            assert body == first
            assert note in {f"⏱ <i>Delayed, from {t:%H:%M}</i>"
                            for t in (before, datetime.datetime.now())}

    @pytest.mark.parametrize("item", [
        ("mil", "aabbcc", "SP-ABC", "LOT1", "Airbus", "A320", 10.0),
        ("int", "aabbcc", "SP-ABC", "LOT1", "Airbus", "A320", 10.0),
        ("anon", "aabbcc", None, "LOT1", None, None, 10.0),
        ("wl", "aabbcc", "SP-ABC", "LOT1", "Airbus", "A320", 10.0, "label", 7),
        SQUAWK,
    ], ids=lambda i: i[0])
    def test_every_aircraft_alert_is_retried(self, dispatch, item):
        dispatch.results = [notifier.RetryLater(), True]
        dispatch.run(item)
        assert len(dispatch.sent) == 2
        assert "Delayed" not in dispatch.sent[0] and "Delayed" in dispatch.sent[1]

    def test_delay_note_keeps_the_first_time_and_does_not_leak(self, monkeypatch):
        now = [1_000_000.0]
        monkeypatch.setattr(collector.time, "time", lambda: now[0])
        monkeypatch.setattr(collector, "_RETRY_DELAYS_SEC", (0, 0, 0))
        seen = []

        def send(item):
            seen.append(notifier._thread_local.delayed_since)
            return notifier.RetryLater()
        monkeypatch.setattr(collector, "_dispatch_one", send)
        retries = collector._RetryQueue()
        retries.add(("txt", "x"), 0)
        for _ in range(2):
            now[0] += 600
            retries.retry_due()
        assert seen == [1_000_000.0, 1_000_000.0]
        assert notifier._thread_local.delayed_since is None

    def test_failure_does_not_hold_up_the_next_alert(self, dispatch):
        dispatch.results = [notifier.RetryLater(0.3), True, True]
        dispatch.run(("txt", "first"), ("txt", "second"), settle=0.3)
        assert dispatch.sent == ["first", "second", "first"]
        assert dispatch.times[2] - dispatch.times[0] >= 0.29    # retry_after honoured

    def test_own_delay_applies_when_telegram_names_none(self, dispatch):
        dispatch.results = [notifier.RetryLater(), True]
        dispatch.run(("txt", "x"))
        assert dispatch.times[1] - dispatch.times[0] >= 0.045

    def test_gives_up_after_the_last_delay(self, dispatch, caplog):
        dispatch.results = [notifier.RetryLater() for _ in range(4)]
        with caplog.at_level(logging.WARNING, logger="collector"):
            dispatch.run(("txt", "x"), settle=0.15)
        assert len(dispatch.sent) == 4      # one try and three retries
        assert any("Giving up on an undelivered txt alert after 4 tries"
                   in r.getMessage() for r in caplog.records)

    @pytest.mark.parametrize("result", [False, None, True])
    def test_no_retry_of_a_final_result(self, dispatch, result):
        dispatch.results = [result]
        dispatch.run(("txt", "x"), settle=0.1)
        assert dispatch.sent == ["x"]

    def test_retry_that_raises_is_logged_and_dropped(self, dispatch, monkeypatch, caplog):
        calls = []

        def squawk(*a):
            calls.append(getattr(notifier._thread_local, "delayed_since", None))
            if len(calls) == 1:
                return notifier.RetryLater()
            raise RuntimeError("boom")
        monkeypatch.setattr(notifier, "notify_squawk", squawk)
        # run() waits while `results` is not empty: hold it until the retry ran.
        dispatch.results = [None]
        real_logged = collector._dispatch_logged

        def logged(item):
            try:
                return real_logged(item)
            finally:
                if len(calls) == 2:
                    dispatch.results.clear()
        monkeypatch.setattr(collector, "_dispatch_logged", logged)
        with caplog.at_level(logging.ERROR, logger="collector"):
            dispatch.run(SQUAWK)
        assert calls[0] is None and calls[1] is not None and len(calls) == 2
        assert any("Notification dispatch error" in r.getMessage() for r in caplog.records)

    def test_waiting_list_is_bounded(self, monkeypatch, caplog):
        monkeypatch.setattr(collector, "_RETRY_MAX_WAITING", 2)
        retries = collector._RetryQueue()
        with caplog.at_level(logging.WARNING, logger="collector"):
            for i in range(3):
                retries.add(("txt", str(i)), 0)
        assert len(retries) == 2
        assert len(caplog.records) == 1

    def test_default_schedule_covers_hours(self):
        """An evening without internet must not lose the alerts."""
        assert 3 * 3600 < sum(collector._RETRY_DELAYS_SEC) < 6 * 3600

    def test_waiting_retries_do_not_delay_shutdown(self, dispatch, monkeypatch, caplog):
        monkeypatch.setattr(collector, "_RETRY_DELAYS_SEC", (3600,))
        dispatch.results = [notifier.RetryLater()]
        started = time.monotonic()
        with caplog.at_level(logging.WARNING, logger="collector"):
            dispatch.run(("txt", "x"))
        assert time.monotonic() - started < 1
        assert any("Stopping with 1 undelivered" in r.getMessage() for r in caplog.records)

    def test_shutdown_is_bounded_when_the_queue_is_full(self, monkeypatch, caplog):
        """The consumer is stuck in a send and the queue has no room for the
        stop signal: stopping must give up, not block for ever."""
        q = queue.Queue(maxsize=1)
        q.put(("txt", "x"))
        monkeypatch.setattr(collector, "_notification_queue", q)
        release = threading.Event()
        stuck = threading.Thread(target=release.wait, daemon=True)
        stuck.start()
        monkeypatch.setattr(collector, "_consumer_thread", stuck)
        started = time.monotonic()
        with caplog.at_level(logging.WARNING, logger="collector"):
            collector.stop_notification_consumer(timeout=0.4)
        assert time.monotonic() - started < 1
        assert any("still full at shutdown" in r.getMessage() for r in caplog.records)
        release.set()


@pytest.fixture
def clock(monkeypatch):
    now = [10_000.0]
    monkeypatch.setattr(collector.time, "monotonic", lambda: now[0])
    return now


@pytest.fixture
def outbox(monkeypatch):
    """Direct sends and queued alerts; `ok` scripts the direct result."""
    box = types.SimpleNamespace(direct=[], queued=[], ok=True)
    monkeypatch.setattr(notifier, "_send", lambda t: box.direct.append(t) or box.ok)
    monkeypatch.setattr(collector, "_enqueue_alert",
                        lambda item: box.queued.append(item) or True)
    monkeypatch.setattr(notifier, "telegram_enabled", lambda: True)
    return box


class TestRecordingWatch:
    ERROR = sqlite3.OperationalError("database or disk is full")

    def _fail(self, watch, clock, seconds, error=None):
        for _ in range(int(seconds // 5)):
            clock[0] += 5
            try:
                raise error or self.ERROR
            except sqlite3.Error as exc:
                watch.failed(exc)

    def test_alerts_once_after_five_minutes_and_on_recovery(self, clock, outbox):
        watch = collector._RecordingWatch()
        self._fail(watch, clock, 300)
        assert outbox.direct == []
        self._fail(watch, clock, 3600)
        assert len(outbox.direct) == 1
        assert "not recording" in outbox.direct[0]
        assert "database or disk is full" in outbox.direct[0]
        watch.committed()
        assert len(outbox.queued) == 1 and "recording again" in outbox.queued[0][1]
        watch.committed()
        assert len(outbox.queued) == 1

    def test_short_trouble_is_silent(self, clock, outbox):
        watch = collector._RecordingWatch()
        for _ in range(5):
            self._fail(watch, clock, 200)
            watch.committed()
        assert outbox.direct == [] and outbox.queued == []

    def test_a_few_failures_far_apart_are_not_an_outage(self, clock, outbox):
        watch = collector._RecordingWatch()
        for _ in range(4):
            self._fail(watch, clock, 5)
            clock[0] += 3600
        assert outbox.direct == []

    def test_old_trouble_and_a_quiet_night_are_not_an_outage(self, clock, outbox):
        """A minute of failures, hours of empty sky (nothing written, so no
        committed()), then one more failure."""
        watch = collector._RecordingWatch()
        self._fail(watch, clock, 60)
        clock[0] += 4 * 3600
        self._fail(watch, clock, 5)
        assert outbox.direct == []
        self._fail(watch, clock, 300)       # and now a real one
        assert len(outbox.direct) == 1 and "for 5 min" in outbox.direct[0]

    def test_quiet_gap_does_not_end_an_alerted_outage(self, clock, outbox):
        watch = collector._RecordingWatch()
        self._fail(watch, clock, 600)
        clock[0] += 4 * 3600
        self._fail(watch, clock, 600)
        assert len(outbox.direct) == 1      # still the same outage
        watch.committed()
        assert len(outbox.queued) == 1
        assert "down for 259 min" in outbox.queued[0][1]    # all of it

    def test_undelivered_alert_is_tried_again_later(self, clock, outbox):
        outbox.ok = notifier.RetryLater()
        watch = collector._RecordingWatch()
        self._fail(watch, clock, 880)
        assert len(outbox.direct) == 1
        outbox.ok = True
        self._fail(watch, clock, 3600)
        assert len(outbox.direct) == 2

    def test_traceback_is_logged_on_change_and_every_ten_minutes(
            self, clock, outbox, caplog):
        watch = collector._RecordingWatch()
        with caplog.at_level(logging.ERROR, logger="collector"):
            self._fail(watch, clock, 1200)
            self._fail(watch, clock, 10, sqlite3.OperationalError("database is locked"))
        assert len([r for r in caplog.records if r.exc_info]) == 3

    def test_error_text_is_escaped(self, clock, outbox):
        watch = collector._RecordingWatch()
        self._fail(watch, clock, 600, sqlite3.OperationalError("a <b> & c"))
        assert "a &lt;b&gt; &amp; c" in outbox.direct[0]


class TestDiskWatch:
    @pytest.fixture(autouse=True)
    def setup(self, monkeypatch, clock, outbox):
        self.free = [10.0]
        self.clock, self.outbox = clock, outbox
        self.paths = []
        monkeypatch.setattr(config, "DB_PATH", "/data/x/history.db")
        monkeypatch.setattr(config, "DISK_FREE_ALERT_GB", 3.0)

        def usage(path):
            self.paths.append(path)
            if isinstance(self.free[0], Exception):
                raise self.free[0]
            return types.SimpleNamespace(free=int(self.free[0] * GB))
        monkeypatch.setattr(collector.shutil, "disk_usage", usage)
        self.watch = collector._DiskWatch()

    def _at(self, free, wait=600):
        self.free[0] = free
        self.clock[0] += wait
        self.watch.check()
        return len(self.outbox.queued)

    def test_alerts_once_and_again_after_recovery(self):
        assert self._at(3.0) == 0
        assert self._at(2.9) == 1
        assert "2.9 GB free" in self.outbox.queued[0][1]
        assert "/data/x" in self.outbox.queued[0][1]
        assert self._at(2.0) == 1
        assert self._at(3.1) == 1       # hovering around the limit
        assert self._at(2.9) == 1
        assert self._at(3.5) == 1
        assert self._at(2.9) == 2
        assert set(self.paths) == {"/data/x"}

    def test_reminds_once_a_day(self):
        assert self._at(1.0) == 1
        assert self._at(1.0, wait=23 * 3600) == 1
        assert self._at(1.0, wait=3600) == 2

    def test_checks_every_ten_minutes_only(self):
        self._at(10)
        self._at(1, wait=599)
        assert len(self.paths) == 1

    def test_zero_turns_it_off(self, monkeypatch):
        monkeypatch.setattr(config, "DISK_FREE_ALERT_GB", 0.0)
        assert self._at(0.0) == 0
        assert self.paths == []

    def test_unreadable_disk_is_logged(self, caplog):
        with caplog.at_level(logging.WARNING, logger="collector"):
            assert self._at(OSError("gone")) == 0
        assert any("gone" in r.getMessage() for r in caplog.records)

    def test_without_telegram_it_only_logs(self, monkeypatch, caplog):
        monkeypatch.setattr(notifier, "telegram_enabled", lambda: False)
        with caplog.at_level(logging.WARNING, logger="collector"):
            assert self._at(1.0) == 0
        assert any("Low disk space" in r.getMessage() for r in caplog.records)


def test_listener_backs_off_and_recovers(monkeypatch, caplog):
    script = [OSError("down")] * 8 + [[], OSError("down again"), KeyboardInterrupt()]
    sleeps = []

    def updates(offset, timeout):
        step = script.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step
    monkeypatch.setattr(notifier, "_get_updates", updates)
    monkeypatch.setattr(notifier.database, "connect", lambda path: None)
    monkeypatch.setattr(notifier.time, "sleep", sleeps.append)
    with caplog.at_level(logging.INFO, logger="notifier"), pytest.raises(KeyboardInterrupt):
        notifier._listener_loop("x")
    assert sleeps == [5, 10, 20, 40, 80, 160, 300, 300, 5]
    failures = [r for r in caplog.records if "getUpdates failed" in r.getMessage()
                and r.levelno == logging.WARNING]
    assert len(failures) == 2       # one line per outage, not one per attempt
