"""A write that fails (locked database) must not leave its connection inside a
transaction (A2612-54). Such a connection keeps its old snapshot: every later
write on it fails too, and the WAL cannot be truncated."""
from __future__ import annotations

import contextlib
import sqlite3

import pytest

from readsbstats import config, database, metrics_collector, notifier, photo_sources
from readsbstats.api import _photos

ROW = {"thumbnail_url": "https://x/t.jpg", "large_url": None, "link_url": None,
       "photographer": None}


def _fetch_specific(conn, monkeypatch, pr, status):
    monkeypatch.setattr(photo_sources, "fetch_photo_with_status", lambda icao: (pr, status))
    monkeypatch.setattr(_photos, "_worker_conn", lambda: contextlib.nullcontext(conn))
    _photos._photo_retry.clear()
    return _photos._resolve_and_cache_photo_miss("aabbcc")


def _photo():
    return photo_sources.PhotoResult(
        thumbnail_url="https://x/t.jpg", large_url=None, link_url=None, photographer=None)


WRITERS = {
    "photo found": lambda c, mp: photo_sources._write_specific(c, "aabbcc", ROW, 1),
    "no photo": lambda c, mp: photo_sources._write_specific(c, "aabbcc", None, 1),
    "type photo": lambda c, mp: photo_sources._write_type(c, "A320", ROW, 1),
    "no type photo": lambda c, mp: photo_sources._write_type(c, "A320", None, 1),
    "api photo": lambda c, mp: _fetch_specific(c, mp, _photo(), "hit"),
    "api no photo": lambda c, mp: _fetch_specific(c, mp, None, "miss"),
    "/watch": lambda c, mp: notifier._watch_add(c, "abcdef"),
    "/unwatch": lambda c, mp: notifier._watch_remove(c, "aaaaaa"),
    "metrics": lambda c, mp: metrics_collector._insert_row(c, 5, {}),
}


@pytest.fixture
def dbs(tmp_path, monkeypatch):
    path = str(tmp_path / "h.db")
    database.init_db(path)
    conn, blocker = database.connect(path), database.connect(path)
    conn.execute("PRAGMA busy_timeout = 0")
    conn.execute("INSERT INTO watchlist (match_type, value, created_at) "
                 "VALUES ('icao', 'aaaaaa', 1)")
    conn.commit()
    monkeypatch.setattr(notifier, "_send", lambda text: True)
    monkeypatch.setattr(config, "DB_PATH", path)
    yield conn, blocker
    conn.close()
    blocker.close()


@pytest.mark.parametrize("name", WRITERS)
def test_writer(dbs, monkeypatch, name):
    conn, blocker = dbs
    blocker.execute("BEGIN IMMEDIATE")
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        WRITERS[name](conn, monkeypatch)
    assert not conn.in_transaction

    # The other writer finishes; the same connection works again and commits.
    blocker.execute("INSERT INTO meta (key, value) VALUES ('k', 'v')")
    blocker.commit()
    before = conn.total_changes
    WRITERS[name](conn, monkeypatch)
    assert conn.total_changes > before
    assert not conn.in_transaction
