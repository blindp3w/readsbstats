"""A2611-R13: bounded retry gate for the type-photo upstream ladder.

When the type ladder errors (step-4/5 source status "error", or
``_fetch_wikipedia_type`` raising) no negative ``type_photos`` row is written, so
every later call re-ran the probe ladder (up to 3 source calls) plus 2
Wikipedia calls. The process-local gate ``photo_sources._type_retry`` bounds
that to one ladder run per type per ``_TYPE_RETRY_SEC``.

The gate is expired by editing its entry (never by patching ``time.monotonic``,
which would break asyncio).
"""
from __future__ import annotations

import time

import pytest

from readsbstats import config, photo_sources
from readsbstats.photo_sources import PhotoResult, resolve_photo
from tests._helpers import make_db

TYPE = "B738"
PROBE = "ffeedd"
SPECIFIC = "aabbcc"
STALE_URL = "https://plnspttrs.net/stale-type.jpg"


@pytest.fixture()
def conn():
    c = make_db()
    c.execute(
        "INSERT INTO aircraft_db (icao_hex, registration, type_code, type_desc, flags) "
        "VALUES (?,?,?,?,?)",
        (PROBE, "SP-AAA", TYPE, "BOEING 737-800", 0),
    )
    c.commit()
    yield c
    c.close()


@pytest.fixture()
def upstream(monkeypatch):
    """Counters for the status-aware ladder and the Wikipedia hop."""
    state = {"calls": [], "ret": (None, "error"), "wiki_calls": 0, "wiki": None}

    def _fake(icao_hex):
        state["calls"].append(icao_hex)
        return state["ret"]

    def _wiki(desc):
        state["wiki_calls"] += 1
        w = state["wiki"]
        if isinstance(w, Exception):
            raise w
        return w

    monkeypatch.setattr(photo_sources, "fetch_photo_with_status", _fake)
    monkeypatch.setattr(photo_sources, "_fetch_wikipedia_type", _wiki)
    monkeypatch.setattr(photo_sources, "_WIKIPEDIA_ENABLED", True)
    return state


def _seed_stale_type(conn, age_days: int = 1) -> None:
    ts = int(time.time()) - (30 + age_days) * 86400
    conn.execute(
        "INSERT INTO type_photos VALUES (?,?,?,?,?,?)",
        (TYPE, STALE_URL, None, None, "Zed", ts),
    )
    conn.commit()


def _expire_gate(type_code: str = TYPE) -> None:
    photo_sources._type_retry[type_code] = time.monotonic() - 1


class TestSourceErrorGate:
    def test_repeated_calls_run_the_ladder_once(self, conn, upstream):
        for _ in range(3):
            assert resolve_photo(conn, "", TYPE) == (None, False)
        assert upstream["calls"] == [PROBE]
        assert upstream["wiki_calls"] == 1
        # No negative row poisoned the cache.
        assert conn.execute("SELECT COUNT(*) FROM type_photos").fetchone()[0] == 0

    def test_wikipedia_raise_is_gated_too(self, conn, upstream):
        upstream["ret"] = (None, "miss")
        upstream["wiki"] = ValueError("undecodable")
        for _ in range(3):
            assert resolve_photo(conn, "", TYPE) == (None, False)
        assert upstream["calls"] == [PROBE]
        assert upstream["wiki_calls"] == 1
        assert conn.execute("SELECT COUNT(*) FROM type_photos").fetchone()[0] == 0

    def test_stale_positive_row_served_while_gated(self, conn, upstream):
        _seed_stale_type(conn)
        first = resolve_photo(conn, "", TYPE)
        assert first[1] is True and first[0]["thumbnail_url"] == STALE_URL
        again = resolve_photo(conn, "", TYPE)
        assert again[1] is True and again[0]["thumbnail_url"] == STALE_URL
        assert upstream["calls"] == [PROBE]
        assert upstream["wiki_calls"] == 1

    def test_expired_gate_retries(self, conn, upstream):
        resolve_photo(conn, "", TYPE)
        assert upstream["calls"] == [PROBE]
        _expire_gate()
        resolve_photo(conn, "", TYPE)
        assert upstream["calls"] == [PROBE, PROBE]
        assert upstream["wiki_calls"] == 2
        # The failed retry re-armed the gate.
        resolve_photo(conn, "", TYPE)
        assert upstream["calls"] == [PROBE, PROBE]

    def test_gate_is_per_type(self, conn, upstream):
        resolve_photo(conn, "", TYPE)
        conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, type_desc, flags) "
            "VALUES ('112233','SP-BBB','A320','AIRBUS A320',0)")
        conn.commit()
        resolve_photo(conn, "", "A320")
        assert upstream["calls"] == [PROBE, "112233"]


class TestGateClearing:
    def test_successful_probe_write_clears_gate(self, conn, upstream):
        resolve_photo(conn, "", TYPE)
        assert TYPE in photo_sources._type_retry
        _expire_gate()
        upstream["ret"] = (PhotoResult(
            thumbnail_url="https://plnspttrs.net/new.jpg", large_url=None,
            link_url=None, photographer="Dana"), "hit")
        res, is_type = resolve_photo(conn, "", TYPE)
        assert is_type is True and res["thumbnail_url"] == "https://plnspttrs.net/new.jpg"
        assert TYPE not in photo_sources._type_retry

    def test_wikipedia_hit_clears_gate(self, conn, upstream):
        resolve_photo(conn, "", TYPE)
        _expire_gate()
        upstream["ret"] = (None, "miss")
        upstream["wiki"] = PhotoResult(
            thumbnail_url="https://upload.wikimedia.org/a.jpg", large_url=None,
            link_url=None, photographer="Wikipedia")
        res, is_type = resolve_photo(conn, "", TYPE)
        assert is_type is True
        assert TYPE not in photo_sources._type_retry

    def test_write_clears_a_still_live_gate(self, conn, upstream):
        # Step 3 (a cached photo of another airframe of the type, zero HTTP)
        # runs before the gate check and writes the type row: the live gate
        # must be dropped by `_write_type` itself, not left to expire.
        resolve_photo(conn, "", TYPE)
        assert photo_sources._type_retry_active(TYPE)
        conn.execute(
            "INSERT INTO photos VALUES (?,?,?,?,?,?)",
            (PROBE, "https://plnspttrs.net/cached.jpg", None, None, "Kim",
             int(time.time())))
        conn.commit()
        res, is_type = resolve_photo(conn, "", TYPE)
        assert is_type is True and res["thumbnail_url"] == "https://plnspttrs.net/cached.jpg"
        assert TYPE not in photo_sources._type_retry

    def test_confirmed_miss_writes_negative_and_clears_gate(self, conn, upstream):
        resolve_photo(conn, "", TYPE)
        _expire_gate()
        upstream["ret"] = (None, "miss")
        upstream["wiki"] = None
        assert resolve_photo(conn, "", TYPE) == (None, False)
        assert TYPE not in photo_sources._type_retry
        row = conn.execute(
            "SELECT thumbnail_url FROM type_photos WHERE type_code=?", (TYPE,)
        ).fetchone()
        assert row is not None and row["thumbnail_url"] is None


class TestNotifierStyleCall:
    def test_specific_step_still_runs_while_type_gate_active(self, conn, upstream):
        resolve_photo(conn, "", TYPE)           # arms the gate
        assert upstream["calls"] == [PROBE]
        res = resolve_photo(conn, SPECIFIC, TYPE)
        # Step 4 (specific ICAO) ran; the type ladder (probe + wiki) did not.
        assert upstream["calls"] == [PROBE, SPECIFIC]
        assert upstream["wiki_calls"] == 1
        assert res == (None, False)

    def test_specific_hit_not_blocked_by_gate(self, conn, upstream):
        resolve_photo(conn, "", TYPE)
        upstream["ret"] = (PhotoResult(
            thumbnail_url="https://plnspttrs.net/s.jpg", large_url=None,
            link_url=None, photographer="P"), "hit")
        res, is_type = resolve_photo(conn, SPECIFIC, TYPE)
        assert is_type is False and res["thumbnail_url"] == "https://plnspttrs.net/s.jpg"


class TestLruCap:
    def test_cap_evicts_oldest(self, monkeypatch):
        monkeypatch.setattr(photo_sources, "_TYPE_RETRY_MAX", 3)
        for t in ("T1", "T2", "T3", "T4"):
            photo_sources._type_retry_set(t)
        assert list(photo_sources._type_retry) == ["T2", "T3", "T4"]
        photo_sources._type_retry_set("T2")     # refresh moves to the end
        photo_sources._type_retry_set("T5")
        assert list(photo_sources._type_retry) == ["T4", "T2", "T5"]

    def test_active_prunes_expired(self):
        photo_sources._type_retry_set("T1")
        assert photo_sources._type_retry_active("T1") is True
        _expire_gate("T1")
        assert photo_sources._type_retry_active("T1") is False
        assert "T1" not in photo_sources._type_retry
