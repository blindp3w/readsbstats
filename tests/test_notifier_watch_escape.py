"""Regression for W-1 (Audit 2026-06-01): /watch and /unwatch confirmations
must HTML-escape user-supplied values before interpolating into Telegram's
HTML parse mode. Without escaping, a value containing `<`, `>`, or `&` causes
Telegram to reject the message with HTTP 400 and the confirmation is silently
dropped.

Per CLAUDE.md / notifier conventions: every dynamic field interpolated into a
Telegram caption must pass through `notifier._h(...)`.
"""
from __future__ import annotations

import time

import pytest

from readsbstats import notifier
from tests._helpers import make_db


@pytest.fixture()
def db_conn():
    conn = make_db()
    yield conn
    conn.close()


def _sent_capture(monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(notifier, "_send", lambda txt: sent.append(txt))
    return sent


class TestWatchAddEscapes:
    def test_rejected_value_reply_escapes_lt_gt_amp(self, db_conn, monkeypatch):
        """A2611-18: a value that can never match is refused, and the rejection
        reply echoes it through `_h()` (raw `<`/`&` would make Telegram 400)."""
        sent = _sent_capture(monkeypatch)
        notifier._watch_add(db_conn, "a<b&c")
        assert len(sent) == 1
        payload = sent[0]
        assert "Added" not in payload
        assert "&lt;" in payload
        assert "&amp;" in payload
        # The raw substring `A<B&C` (uppercased dynamic field) must NOT appear
        assert "A<B&C" not in payload
        assert "a<b&c" not in payload
        # nothing was stored
        assert db_conn.execute("SELECT COUNT(*) FROM watchlist").fetchone()[0] == 0

    def test_rejected_values_never_stored(self, db_conn, monkeypatch):
        sent = _sent_capture(monkeypatch)
        for bad in ("two words", "a" * 13, "x_y", "ab/cd"):
            notifier._watch_add(db_conn, bad)
        assert len(sent) == 4
        assert db_conn.execute("SELECT COUNT(*) FROM watchlist").fetchone()[0] == 0

    def test_valid_registration_and_icao_still_added(self, db_conn, monkeypatch):
        sent = _sent_capture(monkeypatch)
        notifier._watch_add(db_conn, "SP-LRA")
        notifier._watch_add(db_conn, "4CA8D3")
        rows = db_conn.execute(
            "SELECT match_type, value FROM watchlist ORDER BY id").fetchall()
        assert [tuple(r) for r in rows] == [
            ("registration", "sp-lra"), ("icao", "4ca8d3")]
        assert all("Added" in m for m in sent)

    def test_already_watching_escapes(self, db_conn, monkeypatch):
        sent = _sent_capture(monkeypatch)
        notifier._watch_add(db_conn, "sp-lra")
        sent.clear()
        notifier._watch_add(db_conn, "sp-lra")
        assert sent and "Already" in sent[0]
        assert "SP-LRA" in sent[0]


class TestWatchRemoveEscapes:
    def test_removed_message_escapes(self, db_conn, monkeypatch):
        sent = _sent_capture(monkeypatch)
        # Seed a watchlist row whose value contains HTML metachars, then remove.
        db_conn.execute(
            "INSERT INTO watchlist (match_type, value, label, created_at) "
            "VALUES (?,?,NULL,?)",
            ("registration", "a<b&c", int(time.time())),
        )
        db_conn.commit()
        notifier._watch_remove(db_conn, "a<b&c")
        assert sent and "Removed" in sent[0]
        assert "&lt;" in sent[0]
        assert "&amp;" in sent[0]
        assert "A<B&C" not in sent[0]

    def test_not_in_watchlist_escapes(self, db_conn, monkeypatch):
        sent = _sent_capture(monkeypatch)
        # Nothing seeded — _watch_remove falls through and emits "Not in".
        notifier._watch_remove(db_conn, "a<b&c")
        assert sent and "Not in watchlist" in sent[0]
        assert "&lt;" in sent[0]
        assert "&amp;" in sent[0]
        assert "A<B&C" not in sent[0]
