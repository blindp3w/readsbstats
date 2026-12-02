"""A2611-R15 (Telegram side): type_desc must be paired with the type actually chosen.

The chosen type is COALESCE(feed/flight type, aircraft_db.type_code,
adsbx_overrides.type_code) — mirrors api/_deps._ENRICH_DESC.  A description
that belongs to a different type than the one shown must never be displayed.
"""
from __future__ import annotations

import time

import pytest

from readsbstats import config, database, enrichment, notifier
from readsbstats.collector import _enrich
from tests._helpers import make_db


def _adb(conn, icao, type_code, type_desc, reg="SP-XYZ"):
    conn.execute(
        "INSERT INTO aircraft_db (icao_hex, registration, type_code, type_desc, flags) "
        "VALUES (?, ?, ?, ?, 0)", (icao, reg, type_code, type_desc))
    conn.commit()


def _axo(conn, icao, type_code, type_desc):
    now = int(time.time())
    conn.execute(
        "INSERT INTO adsbx_overrides (icao_hex, flags, registration, type_code, "
        "type_desc, first_seen, last_seen) VALUES (?, 0, NULL, ?, ?, ?, ?)",
        (icao, type_code, type_desc, now, now))
    conn.commit()


def _flight(conn, icao, aircraft_type, *, active=False):
    now = int(time.time())
    conn.execute(
        "INSERT INTO flights (icao_hex, registration, aircraft_type, first_seen, "
        "last_seen, max_distance_nm, max_gs, max_alt_baro, callsign) "
        "VALUES (?, 'SP-XYZ', ?, ?, ?, 100.0, 450.0, 35000, 'LOT1')",
        (icao, aircraft_type, now, now))
    fid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    if active:
        conn.execute("INSERT INTO active_flights (icao_hex, flight_id, last_seen) "
                     "VALUES (?, ?, ?)", (icao, fid, now))
    conn.commit()
    return fid


class TestEnrichTypeDescPairing:
    @pytest.fixture(autouse=True)
    def setup(self):
        enrichment.clear_cache()
        self.conn = make_db()
        yield
        self.conn.close()

    def test_feed_type_differs_from_db_type_drops_desc(self):
        _adb(self.conn, "488001", "A21N", "AIRBUS A-321neo")
        _, atype, tdesc, _, _ = _enrich(self.conn, "488001", None, "B38M")
        assert atype == "B38M"
        assert tdesc is None

    def test_feed_type_null_uses_db_type_and_desc(self):
        _adb(self.conn, "488001", "A21N", "AIRBUS A-321neo")
        _, atype, tdesc, _, _ = _enrich(self.conn, "488001", None, None)
        assert (atype, tdesc) == ("A21N", "AIRBUS A-321neo")

    def test_feed_type_equals_db_type_keeps_desc(self):
        _adb(self.conn, "488001", "A21N", "AIRBUS A-321neo")
        _, atype, tdesc, _, _ = _enrich(self.conn, "488001", None, "A21N")
        assert (atype, tdesc) == ("A21N", "AIRBUS A-321neo")

    def test_db_mismatch_but_adsbx_type_matches_feed_uses_adsbx_desc(self):
        _adb(self.conn, "488001", "A21N", "AIRBUS A-321neo")
        _axo(self.conn, "488001", "B38M", "BOEING 737-8 MAX")
        _, atype, tdesc, _, _ = _enrich(self.conn, "488001", None, "B38M")
        assert (atype, tdesc) == ("B38M", "BOEING 737-8 MAX")

    def test_adsbx_of_another_type_is_not_used_either(self):
        # Neither source describes the chosen (feed) type: the override's
        # description of a third type must not ride along.
        _adb(self.conn, "488001", "A21N", "AIRBUS A-321neo")
        _axo(self.conn, "488001", "A320", "Airbus A320")
        _, atype, tdesc, _, _ = _enrich(self.conn, "488001", None, "B38M")
        assert (atype, tdesc) == ("B38M", None)

    def test_db_type_null_feed_type_set_drops_db_desc(self):
        # aircraft_db has a desc but no type_code: it is not paired with the feed type
        _adb(self.conn, "488001", None, "SOME DESC")
        _, atype, tdesc, _, _ = _enrich(self.conn, "488001", None, "B38M")
        assert (atype, tdesc) == ("B38M", None)

    def test_adsbx_only_fills_type_and_desc(self):
        _axo(self.conn, "488001", "B38M", "BOEING 737-8 MAX")
        _, atype, tdesc, _, found = _enrich(self.conn, "488001", None, None)
        assert (atype, tdesc, found) == ("B38M", "BOEING 737-8 MAX", True)


class TestTypePhotoNoteUsesChosenType:
    @pytest.fixture(autouse=True)
    def setup(self, monkeypatch, tmp_path):
        enrichment.clear_cache()
        db_path = str(tmp_path / "test.db")
        conn = database.connect(db_path)
        conn.executescript(database.DDL)
        database._migrate(conn)
        monkeypatch.setattr(config, "DB_PATH", db_path)
        monkeypatch.setattr(config, "TELEGRAM_PHOTOS", 1)
        self.conn = conn
        yield
        conn.close()

    def test_mismatched_airframe_note_shows_feed_type_not_db_desc(self, monkeypatch):
        now = int(time.time())
        self.conn.execute(
            "INSERT INTO type_photos (type_code, thumbnail_url, large_url, link_url, "
            "photographer, fetched_at) VALUES ('B38M', 'https://example.com/b38m.jpg', "
            "NULL, NULL, NULL, ?)", (now,))
        self.conn.commit()
        _adb(self.conn, "488001", "A21N", "AIRBUS A-321neo")
        reg, atype, tdesc, _, _ = _enrich(self.conn, "488001", "SP-XYZ", "B38M")
        sent = []
        monkeypatch.setattr(notifier, "_send_photo",
                            lambda url, cap, **kw: sent.append(cap) or True)
        notifier.notify_military("488001", reg, "LOT1", tdesc, atype, 100.0)
        assert len(sent) == 1
        assert "<i>Photo: B38M — not this specific aircraft</i>" in sent[0]
        assert "AIRBUS A-321neo" not in sent[0]


class TestSummaryAndStatusTypeDesc:
    @pytest.fixture(autouse=True)
    def setup(self, monkeypatch):
        self.conn = make_db()
        self.sent = []
        monkeypatch.setattr(notifier, "_send", lambda txt: self.sent.append(txt))
        yield
        self.conn.close()

    def test_summary_mismatch_shows_flight_type_not_adb_desc(self):
        _adb(self.conn, "aaa111", "A21N", "AIRBUS A-321neo")
        _flight(self.conn, "aaa111", "B38M")
        notifier.send_daily_summary(self.conn)
        msg = self.sent[0]
        assert "(B38M)" in msg
        assert "AIRBUS A-321neo" not in msg

    def test_summary_axo_of_another_type_not_used(self):
        _adb(self.conn, "aaa111", "A21N", "AIRBUS A-321neo")
        _axo(self.conn, "aaa111", "A320", "Airbus A320")
        _flight(self.conn, "aaa111", "B38M")
        notifier.send_daily_summary(self.conn)
        msg = self.sent[0]
        assert "(B38M)" in msg
        assert "Airbus A320" not in msg

    def test_summary_null_flight_type_shows_adb_desc(self):
        _adb(self.conn, "aaa111", "A21N", "AIRBUS A-321neo")
        _flight(self.conn, "aaa111", None)
        notifier.send_daily_summary(self.conn)
        assert "(AIRBUS A-321neo)" in self.sent[0]

    def test_summary_null_flight_type_adb_without_type_code_shows_desc(self):
        _adb(self.conn, "aaa111", None, "SOME DESC")
        _flight(self.conn, "aaa111", None)
        notifier.send_daily_summary(self.conn)
        assert "(SOME DESC)" in self.sent[0]

    def test_summary_matching_type_shows_desc(self):
        _adb(self.conn, "aaa111", "A21N", "AIRBUS A-321neo")
        _flight(self.conn, "aaa111", "A21N")
        notifier.send_daily_summary(self.conn)
        assert "(AIRBUS A-321neo)" in self.sent[0]

    def test_summary_adsbx_desc_when_adb_mismatched(self):
        _adb(self.conn, "aaa111", "A21N", "AIRBUS A-321neo")
        _axo(self.conn, "aaa111", "B38M", "BOEING 737-8 MAX")
        _flight(self.conn, "aaa111", "B38M")
        notifier.send_daily_summary(self.conn)
        msg = self.sent[0]
        assert "(BOEING 737-8 MAX)" in msg
        assert "AIRBUS A-321neo" not in msg

    def test_status_mismatch_shows_flight_type_not_adb_desc(self):
        _adb(self.conn, "bbb222", "A21N", "AIRBUS A-321neo")
        _flight(self.conn, "bbb222", "B38M", active=True)
        notifier._send_status(self.conn)
        msg = self.sent[0]
        assert "— B38M" in msg
        assert "AIRBUS A-321neo" not in msg

    def test_status_null_flight_type_shows_adb_desc(self):
        _adb(self.conn, "bbb222", "A21N", "AIRBUS A-321neo")
        _flight(self.conn, "bbb222", None, active=True)
        notifier._send_status(self.conn)
        assert "— AIRBUS A-321neo" in self.sent[0]

    def test_status_null_flight_type_adb_type_only_shows_chosen_type(self):
        # adb row has a type but its desc is NULL: fall back to the chosen type code
        _adb(self.conn, "bbb222", "A21N", None)
        _flight(self.conn, "bbb222", None, active=True)
        notifier._send_status(self.conn)
        assert "— A21N" in self.sent[0]
