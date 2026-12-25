"""A2611-R01: bounded retry gate for the specific-ICAO photo upstream ladder.

Inside the 7-day grace (and on an all-sources-error outage) the stale positive
row is served but ``fetched_at`` is deliberately not bumped, so without a gate
every view re-ran ``fetch_photo_with_status`` (up to 3 outbound calls). The
process-local gate ``_photos._photo_retry`` bounds that to one ladder run per
ICAO per ``_PHOTO_RETRY_SEC``.

The gate is expired by editing its entry (never by patching ``time.monotonic``,
which would break asyncio).
"""
from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from readsbstats import config, enrichment, photo_sources, web
from readsbstats import cache
from readsbstats.api import _deps, _photos
from readsbstats.photo_sources import PhotoResult
from tests._helpers import make_db

ICAO = "aabbcc"
STALE_URL = "https://airport-data.com/t.jpg"
TYPE_URL = "https://plnspttrs.net/type.jpg"


@pytest.fixture()
def db_conn():
    conn = make_db()
    enrichment.clear_cache()
    # A2612-01: the photo endpoint only looks up aircraft this receiver saw.
    conn.execute(
        "INSERT INTO flights (icao_hex, first_seen, last_seen, lat_min, lat_max, lon_min, lon_max) "
        "VALUES (?, 1000, 2000, 0, 0, 0, 0)", (ICAO,))
    conn.commit()
    yield conn
    conn.close()


@pytest.fixture()
def client(db_conn, monkeypatch):
    monkeypatch.setattr(_deps, "_db", db_conn)
    monkeypatch.setattr(config, "PREWARM_MAP_CACHE", False)
    cache._cache.clear()
    with TestClient(web.app, raise_server_exceptions=True,
                    headers={"X-Requested-With": "XMLHttpRequest"}) as c:
        yield c


@pytest.fixture()
def upstream(monkeypatch):
    """Replace the status-aware ladder with a counter; ``state["ret"]`` is the
    ``(result, status)`` it returns."""
    state = {"calls": 0, "ret": (None, "miss")}

    def _fake(icao_hex):
        state["calls"] += 1
        return state["ret"]

    monkeypatch.setattr(photo_sources, "fetch_photo_with_status", _fake)
    return state


def _seed_stale(conn, *, age_days: int = 1) -> int:
    """Positive row `age_days` past the cache TTL (inside the 7-day grace)."""
    ts = int(time.time()) - (config.PHOTO_CACHE_DAYS + age_days) * 86400
    conn.execute(
        "INSERT INTO photos VALUES (?,?,?,?,?,?)",
        (ICAO, STALE_URL, None, "https://airport-data.com/p", "Charlie", ts),
    )
    conn.commit()
    return ts


def _expire_gate(icao: str = ICAO) -> None:
    _photos._photo_retry[icao] = time.monotonic() - 1


class TestGraceMissGate:
    def test_repeated_views_run_the_ladder_once(self, client, db_conn, upstream):
        ts = _seed_stale(db_conn)
        for _ in range(5):
            r = client.get(f"/api/aircraft/{ICAO}/photo")
            assert r.status_code == 200
            assert r.json()["thumbnail_url"] == STALE_URL
        assert upstream["calls"] == 1
        # The grace end is unchanged: fetched_at is still not bumped.
        assert db_conn.execute(
            "SELECT fetched_at FROM photos WHERE icao_hex=?", (ICAO,)
        ).fetchone()["fetched_at"] == ts

    def test_expired_gate_retries_upstream(self, client, db_conn, upstream):
        _seed_stale(db_conn)
        client.get(f"/api/aircraft/{ICAO}/photo")
        assert upstream["calls"] == 1
        _expire_gate()
        r = client.get(f"/api/aircraft/{ICAO}/photo")
        assert r.json()["thumbnail_url"] == STALE_URL
        assert upstream["calls"] == 2

    def test_retry_hit_clears_gate_and_refreshes_row(self, client, db_conn, upstream):
        _seed_stale(db_conn)
        client.get(f"/api/aircraft/{ICAO}/photo")
        assert ICAO in _photos._photo_retry
        _expire_gate()
        upstream["ret"] = (PhotoResult(
            thumbnail_url="https://airport-data.com/new.jpg", large_url=None,
            link_url=None, photographer="Dana"), "hit")
        r = client.get(f"/api/aircraft/{ICAO}/photo")
        assert r.json()["thumbnail_url"] == "https://airport-data.com/new.jpg"
        assert ICAO not in _photos._photo_retry
        # Fresh row now satisfies the fast path: no further upstream call.
        client.get(f"/api/aircraft/{ICAO}/photo")
        assert upstream["calls"] == 2

    def test_negative_row_clears_gate(self, client, db_conn, upstream):
        # Past the grace the miss writes a negative row; the gate is dropped
        # because the fast path now answers.
        _seed_stale(db_conn, age_days=8)
        _expire_gate()
        r = client.get(f"/api/aircraft/{ICAO}/photo")
        assert r.json() is None
        assert ICAO not in _photos._photo_retry
        assert db_conn.execute(
            "SELECT thumbnail_url FROM photos WHERE icao_hex=?", (ICAO,)
        ).fetchone()["thumbnail_url"] is None


class TestErrorGate:
    def test_error_without_stale_row_runs_ladder_once(self, client, db_conn, upstream):
        upstream["ret"] = (None, "error")
        for _ in range(3):
            r = client.get(f"/api/aircraft/{ICAO}/photo")
            assert r.status_code == 200
            assert r.json() is None
        assert upstream["calls"] == 1
        # An outage must not poison the cache with a negative row.
        assert db_conn.execute(
            "SELECT COUNT(*) FROM photos WHERE icao_hex=?", (ICAO,)
        ).fetchone()[0] == 0

    def test_error_serves_stale_row_without_retry_storm(self, client, db_conn, upstream):
        _seed_stale(db_conn, age_days=20)  # beyond grace: the outage branch ignores it
        upstream["ret"] = (None, "error")
        for _ in range(4):
            r = client.get(f"/api/aircraft/{ICAO}/photo")
            assert r.json()["thumbnail_url"] == STALE_URL
        assert upstream["calls"] == 1

    def test_gated_miss_still_falls_back_to_type_photo(self, client, db_conn, upstream):
        db_conn.execute(
            "INSERT OR REPLACE INTO aircraft_db (icao_hex, registration, type_code, type_desc) "
            "VALUES (?,?,?,?)", (ICAO, "SP-ABC", "B738", "BOEING 737-800"))
        db_conn.execute(
            "INSERT INTO type_photos VALUES (?,?,?,?,?,?)",
            ("B738", TYPE_URL, None, None, "Eve", int(time.time())))
        db_conn.commit()
        upstream["ret"] = (None, "error")
        for _ in range(3):
            body = client.get(f"/api/aircraft/{ICAO}/photo").json()
            assert body["thumbnail_url"] == TYPE_URL
            assert body["is_type_photo"] is True
        assert upstream["calls"] == 1


def test_error_gate_is_shorter_than_grace_gate(client, db_conn, upstream):
    """An outage gate is short (a blip must not hide photos for an hour);
    the grace gate is long (the photo is known to be gone upstream)."""
    upstream["ret"] = (None, "error")
    client.get(f"/api/aircraft/{ICAO}/photo")
    left = _photos._photo_retry[ICAO] - time.monotonic()
    assert 0 < left <= _photos._PHOTO_RETRY_ERROR_SEC < _photos._PHOTO_RETRY_SEC

    _photos._photo_retry.clear()
    _seed_stale(db_conn)
    upstream["ret"] = (None, "miss")
    client.get(f"/api/aircraft/{ICAO}/photo")
    left = _photos._photo_retry[ICAO] - time.monotonic()
    assert _photos._PHOTO_RETRY_ERROR_SEC < left <= _photos._PHOTO_RETRY_SEC


class TestWorkerClearsLiveGate:
    """The executor worker drops a still-live gate once it has a definitive
    answer (two views raced past the gate check before it was set)."""

    @pytest.fixture(autouse=True)
    def setup(self, db_conn, monkeypatch):
        monkeypatch.setattr(_deps, "_db", db_conn)
        _photos._photo_retry_set(ICAO)
        yield

    def test_hit_clears_live_gate(self, upstream):
        upstream["ret"] = (PhotoResult(
            thumbnail_url="https://airport-data.com/new.jpg", large_url=None,
            link_url=None, photographer="Dana"), "hit")
        _photos._resolve_and_cache_photo_miss(ICAO)
        assert ICAO not in _photos._photo_retry

    def test_negative_row_clears_live_gate(self, db_conn, upstream):
        _seed_stale(db_conn, age_days=8)  # past the grace → negative row
        _photos._resolve_and_cache_photo_miss(ICAO)
        assert ICAO not in _photos._photo_retry


def test_gate_is_lru_capped(monkeypatch):
    monkeypatch.setattr(_photos, "_PHOTO_RETRY_MAX", 3)
    for i in range(10):
        _photos._photo_retry_set(f"a{i:05d}")
    assert len(_photos._photo_retry) == 3
    assert "a00009" in _photos._photo_retry
