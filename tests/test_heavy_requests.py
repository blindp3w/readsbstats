"""A2612-58: heavy cold requests (Stats, Gallery) must not occupy every worker.

One request computes, a few wait for a limited time, the rest get 503 with
Retry-After. A compute that takes too long gets 504. The hourly prewarm waits as long as it needs and has no limit.
"""

import re
import threading
import time
from pathlib import Path

import pytest
from fastapi import HTTPException

from readsbstats import cache, database
from readsbstats.api import _deps, aircraft, stats


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    conn = database.connect(":memory:")
    conn.executescript(database.DDL)
    database._migrate(conn)
    monkeypatch.setattr(_deps, "_db", conn)
    cache._cache.clear()
    yield conn
    cache._cache.clear()
    conn.close()


def _stats(n):
    return stats.api_stats(from_ts=n, to_ts=n + 1000)


def _gallery(n):
    return aircraft.api_aircraft_flagged(
        flags=None, limit=50, offset=n, sort_by=None, sort_dir=None)


ENDPOINTS = [
    pytest.param(_stats, stats, "_compute_stats_sync", "_stats_compute_lock", id="stats"),
    pytest.param(_gallery, aircraft, "_compute_flagged", "_flagged_compute_lock", id="gallery"),
]


@pytest.mark.parametrize("call, module, compute, gate_name", ENDPOINTS)
def test_burst_of_different_requests_leaves_workers_free(
        call, module, compute, gate_name, monkeypatch):
    release, started = threading.Event(), threading.Event()

    def slow(*_a):
        started.set()
        release.wait(5)
        return {"ok": True}

    monkeypatch.setattr(module, compute, slow)
    outcome = []

    def hit(n):
        try:
            outcome.append(call(n))
        except HTTPException as e:
            outcome.append(e)

    threads = [threading.Thread(target=hit, args=(n,)) for n in range(12)]
    threads[0].start()
    assert started.wait(2)
    for t in threads[1:]:
        t.start()
    refused = 12 - 1 - cache.ComputeGate.MAX_WAITING
    deadline = time.monotonic() + 3
    while len(outcome) < refused and time.monotonic() < deadline:
        time.sleep(0.005)
    # Answered while the first one is still computing.
    assert len(outcome) == refused
    for e in outcome:
        assert e.status_code == 503
        assert int(e.headers["Retry-After"]) > 0
    release.set()
    for t in threads:
        t.join(5)
    assert outcome[refused:] == [{"ok": True}] * (1 + cache.ComputeGate.MAX_WAITING)


@pytest.mark.parametrize("call, module, compute, gate_name", ENDPOINTS)
def test_waiting_ends_after_the_limit(call, module, compute, gate_name, monkeypatch):
    monkeypatch.setattr(cache.ComputeGate, "WAIT_SEC", 0.05)
    with getattr(cache, gate_name):                      # e.g. the prewarm
        t0 = time.monotonic()
        with pytest.raises(HTTPException) as e:
            call(1)
        assert 0.04 < time.monotonic() - t0 < 2
    assert e.value.status_code == 503
    call(1)                                              # free again


@pytest.mark.parametrize("call, module, compute, gate_name", ENDPOINTS)
def test_a_failed_compute_frees_the_gate(call, module, compute, gate_name, monkeypatch):
    def boom(*_a):
        raise RuntimeError("bug")
    with monkeypatch.context() as m:
        m.setattr(module, compute, boom)
        for _ in range(cache.ComputeGate.MAX_WAITING + 2):
            with pytest.raises(RuntimeError):
                call(1)
    call(1)


def _endless(conn):
    return conn.execute(
        "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) SELECT MAX(x) FROM c"
    ).fetchone()


@pytest.mark.parametrize("call, module, compute, gate_name", ENDPOINTS)
def test_a_request_that_computes_too_long_is_stopped(
        call, module, compute, gate_name, monkeypatch, clean):
    monkeypatch.setattr(_deps, "HEAVY_REQUEST_SEC", 0.1)
    monkeypatch.setattr(module, compute, lambda *_a: _endless(clean))
    with pytest.raises(HTTPException) as e:
        call(1)
    # Not 503: clients ask again for minutes then, and it would stop each time.
    assert e.value.status_code == 504
    assert cache._cache == {}
    # The limit does not stay on the connection, which the thread reuses.
    time.sleep(0.1)
    monkeypatch.undo()
    assert clean.execute(
        "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c LIMIT 300000)"
        " SELECT COUNT(*) FROM c").fetchone()[0] == 300000


def test_the_prewarm_has_no_limits(monkeypatch, clean):
    monkeypatch.setattr(_deps, "HEAVY_REQUEST_SEC", 0)
    monkeypatch.setattr(cache.ComputeGate, "WAIT_SEC", 0)
    monkeypatch.setattr(stats, "_compute_stats_sync", lambda *_a: clean.execute(
        "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c LIMIT 300000)"
        " SELECT COUNT(*) FROM c").fetchone()[0])
    held, done = threading.Event(), threading.Event()

    def other_request():
        with cache._stats_compute_lock:
            held.set()
            done.wait(0.2)
    t = threading.Thread(target=other_request)
    t.start()
    assert held.wait(2)
    cache._prewarm_one("stats", "all")                   # waits for its turn
    t.join(2)
    assert cache._get_cache("stats") == 300000


def test_other_database_errors_are_not_hidden(monkeypatch, clean):
    monkeypatch.setattr(stats, "_compute_stats_sync",
                        lambda *_a: clean.execute("SELECT * FROM no_such_table"))
    with pytest.raises(Exception, match="no such table"):
        _stats(1)


def test_the_answer_comes_before_nginx_gives_up():
    conf = (Path(__file__).parent.parent / "nginx-readsbstats.conf").read_text()
    limits = [int(s) for s in re.findall(r"^\s*proxy_read_timeout\s+(\d+)s;", conf, re.M)]
    assert limits
    assert cache.ComputeGate.WAIT_SEC < _deps.HEAVY_REQUEST_SEC < min(limits)
