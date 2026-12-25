"""
Tests for db_updater.py — CSV parsing and DB import logic.
All network I/O is replaced by monkeypatching _fetch(); no real downloads.
"""

import gzip
import io
import sqlite3
import time

import pytest

from readsbstats import collector, config, database, db_updater


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

from tests._helpers import make_db  # noqa: E402 — kept under section header


def _aircraft_gz(*rows: list[str]) -> bytes:
    """Build gzip-compressed semicolon-delimited aircraft CSV from row lists."""
    text = "\n".join(";".join(r) for r in rows)
    buf = io.BytesIO()
    with gzip.open(buf, "wt") as gz:
        gz.write(text)
    return buf.getvalue()


def _airlines_csv(*rows: list[str]) -> bytes:
    """Build a comma-delimited airlines.dat from row lists (values are auto-quoted)."""
    lines = []
    for row in rows:
        lines.append(",".join(f'"{v}"' for v in row))
    return "\n".join(lines).encode()


class _CleanupFailingConn:
    """Connection proxy whose ROLLBACK and post-failure staging-table DROP both
    raise sqlite3.Error — simulates a connection that is itself broken at the
    moment the updater tries to clean up after its own failure.

    The staging DROP only fails once ``rollback()`` has been attempted, so the
    updater's normal start-of-transaction ``DROP TABLE IF EXISTS`` still works.
    """

    def __init__(self, inner, staging_table):
        self._inner = inner
        self._staging = staging_table
        self.rollback_attempted = False
        self.cleanup_drop_attempted = False

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def rollback(self):
        self.rollback_attempted = True
        raise sqlite3.OperationalError("rollback failed")

    def execute(self, sql, *args, **kw):
        if self.rollback_attempted and sql == f"DROP TABLE IF EXISTS {self._staging}":
            self.cleanup_drop_attempted = True
            raise sqlite3.OperationalError("cleanup drop failed")
        return self._inner.execute(sql, *args, **kw)


# ---------------------------------------------------------------------------
# update_aircraft_db
# ---------------------------------------------------------------------------

class TestUpdateAircraftDb:
    @pytest.fixture(autouse=True)
    def setup(self):
        self.conn = make_db()
        yield
        self.conn.close()

    def test_valid_row_inserted(self, monkeypatch):
        conn = self.conn
        monkeypatch.setattr(db_updater, "_fetch", lambda url: _aircraft_gz(
            ["488001", "SP-ABC", "B738", "1", "BOEING 737-800"],
        ))
        count = db_updater.update_aircraft_db(conn)
        assert count == 1
        row = conn.execute("SELECT * FROM aircraft_db WHERE icao_hex='488001'").fetchone()
        assert row["registration"] == "SP-ABC"
        assert row["type_code"] == "B738"
        assert row["type_desc"] == "BOEING 737-800"
        assert row["flags"] == 1

    def test_duplicate_icao_counted_once(self, monkeypatch):
        """INSERT OR IGNORE drops a duplicate icao_hex, so the returned/logged
        count is the distinct rows inserted, not the parsed-row count.
        Audit 2026-06-20."""
        conn = self.conn
        monkeypatch.setattr(db_updater, "_fetch", lambda url: _aircraft_gz(
            ["abc123", "R1", "A320", "0", "D1"],
            ["abc123", "R2", "A321", "0", "D2"],   # duplicate icao_hex
        ))
        assert db_updater.update_aircraft_db(conn) == 1
        assert conn.execute("SELECT COUNT(*) FROM aircraft_db").fetchone()[0] == 1

    def test_empty_csv_returns_zero(self, monkeypatch):
        conn = self.conn
        monkeypatch.setattr(db_updater, "_fetch", lambda url: _aircraft_gz())
        assert db_updater.update_aircraft_db(conn) == 0

    def test_invalid_hex_chars_skipped(self, monkeypatch):
        conn = self.conn
        monkeypatch.setattr(db_updater, "_fetch", lambda url: _aircraft_gz(
            ["GGGGGG", "SP-BAD", "B738", "0", ""],  # G is not valid hex
            ["488001", "SP-OK",  "A320", "0", ""],
        ))
        assert db_updater.update_aircraft_db(conn) == 1
        assert conn.execute("SELECT COUNT(*) FROM aircraft_db WHERE icao_hex='488001'").fetchone()[0] == 1

    def test_wrong_length_icao_skipped(self, monkeypatch):
        conn = self.conn
        monkeypatch.setattr(db_updater, "_fetch", lambda url: _aircraft_gz(
            ["48800",  "SP-BAD", "B738", "0", ""],   # 5 chars
            ["4880011","SP-BAD", "B738", "0", ""],   # 7 chars
            ["488001", "SP-OK",  "A320", "0", ""],
        ))
        assert db_updater.update_aircraft_db(conn) == 1

    def test_empty_reg_stored_as_null(self, monkeypatch):
        conn = self.conn
        monkeypatch.setattr(db_updater, "_fetch", lambda url: _aircraft_gz(
            ["488001", "", "B738", "0", ""],
        ))
        db_updater.update_aircraft_db(conn)
        row = conn.execute("SELECT registration FROM aircraft_db WHERE icao_hex='488001'").fetchone()
        assert row["registration"] is None

    def test_empty_type_desc_stored_as_null(self, monkeypatch):
        conn = self.conn
        monkeypatch.setattr(db_updater, "_fetch", lambda url: _aircraft_gz(
            ["488001", "SP-ABC", "B738", "0", ""],
        ))
        db_updater.update_aircraft_db(conn)
        row = conn.execute("SELECT type_desc FROM aircraft_db WHERE icao_hex='488001'").fetchone()
        assert row["type_desc"] is None

    def test_invalid_flags_defaults_to_zero(self, monkeypatch):
        conn = self.conn
        monkeypatch.setattr(db_updater, "_fetch", lambda url: _aircraft_gz(
            ["488001", "SP-ABC", "B738", "not_a_number", ""],
        ))
        db_updater.update_aircraft_db(conn)
        row = conn.execute("SELECT flags FROM aircraft_db WHERE icao_hex='488001'").fetchone()
        assert row["flags"] == 0

    def test_binary_military_flag(self, monkeypatch):
        """'10' in the CSV means military-only (position 0 = military)."""
        conn = self.conn
        monkeypatch.setattr(db_updater, "_fetch", lambda url: _aircraft_gz(
            ["488001", "SP-ABC", "B738", "10", ""],
        ))
        db_updater.update_aircraft_db(conn)
        row = conn.execute("SELECT flags FROM aircraft_db WHERE icao_hex='488001'").fetchone()
        assert row["flags"] == 1  # military only

    def test_binary_military_interesting_flags(self, monkeypatch):
        """'11' = military (pos 0) + interesting (pos 1)."""
        conn = self.conn
        monkeypatch.setattr(db_updater, "_fetch", lambda url: _aircraft_gz(
            ["488001", "SP-ABC", "B738", "11", ""],
        ))
        db_updater.update_aircraft_db(conn)
        row = conn.execute("SELECT flags FROM aircraft_db WHERE icao_hex='488001'").fetchone()
        assert row["flags"] == 3  # military(1) + interesting(2)

    def test_binary_ladd_flag(self, monkeypatch):
        """'0001' = LADD only (position 3)."""
        conn = self.conn
        monkeypatch.setattr(db_updater, "_fetch", lambda url: _aircraft_gz(
            ["488001", "SP-ABC", "B738", "0001", ""],
        ))
        db_updater.update_aircraft_db(conn)
        row = conn.execute("SELECT flags FROM aircraft_db WHERE icao_hex='488001'").fetchone()
        assert row["flags"] == 8  # LADD only

    def test_binary_pia_flag(self, monkeypatch):
        """'0010' = PIA only (position 2)."""
        conn = self.conn
        monkeypatch.setattr(db_updater, "_fetch", lambda url: _aircraft_gz(
            ["488001", "SP-ABC", "B738", "0010", ""],
        ))
        db_updater.update_aircraft_db(conn)
        row = conn.execute("SELECT flags FROM aircraft_db WHERE icao_hex='488001'").fetchone()
        assert row["flags"] == 4  # PIA only

    def test_binary_military_ladd_flags(self, monkeypatch):
        """'1001' = military (pos 0) + LADD (pos 3)."""
        conn = self.conn
        monkeypatch.setattr(db_updater, "_fetch", lambda url: _aircraft_gz(
            ["488001", "SP-ABC", "B738", "1001", ""],
        ))
        db_updater.update_aircraft_db(conn)
        row = conn.execute("SELECT flags FROM aircraft_db WHERE icao_hex='488001'").fetchone()
        assert row["flags"] == 9  # military(1) + LADD(8)

    def test_binary_interesting_ladd_flags(self, monkeypatch):
        """'0101' = interesting (pos 1) + LADD (pos 3), NOT military."""
        conn = self.conn
        monkeypatch.setattr(db_updater, "_fetch", lambda url: _aircraft_gz(
            ["aabbcc", "N123AB", "GLF4", "0101", ""],
        ))
        db_updater.update_aircraft_db(conn)
        row = conn.execute("SELECT flags FROM aircraft_db WHERE icao_hex='aabbcc'").fetchone()
        assert row["flags"] == 10   # interesting(2) + LADD(8), no military bit
        assert row["flags"] & 1 == 0

    def test_replaces_previous_data_on_reimport(self, monkeypatch):
        conn = self.conn
        monkeypatch.setattr(db_updater, "_fetch", lambda url: _aircraft_gz(
            ["488001", "SP-OLD", "B737", "0", ""],
        ))
        db_updater.update_aircraft_db(conn)

        monkeypatch.setattr(db_updater, "_fetch", lambda url: _aircraft_gz(
            ["488002", "SP-NEW", "A320", "0", ""],
        ))
        db_updater.update_aircraft_db(conn)

        assert conn.execute("SELECT COUNT(*) FROM aircraft_db WHERE icao_hex='488001'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM aircraft_db WHERE icao_hex='488002'").fetchone()[0] == 1

    def test_empty_line_skipped(self, monkeypatch):
        conn = self.conn
        # CSV with a blank line in the middle
        raw_text = "488001;SP-ABC;B738;0;BOEING 737-800\n\n488002;SP-XYZ;A320;0;AIRBUS A320"
        buf = io.BytesIO()
        with gzip.open(buf, "wt") as gz:
            gz.write(raw_text)
        monkeypatch.setattr(db_updater, "_fetch", lambda url: buf.getvalue())
        assert db_updater.update_aircraft_db(conn) == 2

    def test_parse_failure_before_swap_preserves_old(self, monkeypatch):
        """Audit 2026-05-26: a parse failure (which fires *before* the
        staging-table machinery starts) must leave aircraft_db intact.

        This is the cheap-to-reach branch — the try/except cleanup is a
        no-op because aircraft_db_new was never created. See
        `test_staging_cleanup_runs_on_inside_try_failure` for the
        cleanup-path-exercising variant.
        """
        conn = self.conn
        # Seed an "existing" aircraft_db row that must survive.
        conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, type_desc, flags) "
            "VALUES ('aaaaaa', 'OLD-REG', 'A320', 'Airbus A320', 0)"
        )
        conn.commit()

        n_calls = {"n": 0}
        original_parse = db_updater._parse_flags
        def _boom_parse(s):
            n_calls["n"] += 1
            if n_calls["n"] > 1:
                raise RuntimeError("simulated parse failure")
            return original_parse(s)
        monkeypatch.setattr(db_updater, "_parse_flags", _boom_parse)

        monkeypatch.setattr(db_updater, "_fetch", lambda url: _aircraft_gz(
            ["488001", "SP-NEW",  "B738", "0", ""],
            ["488002", "SP-NEW2", "B738", "0", ""],
            ["488003", "SP-NEW3", "B738", "0", ""],
        ))

        with pytest.raises(RuntimeError, match="simulated parse failure"):
            db_updater.update_aircraft_db(conn)

        rows = conn.execute(
            "SELECT registration FROM aircraft_db WHERE icao_hex='aaaaaa'"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["registration"] == "OLD-REG"

    def test_staging_cleanup_runs_on_inside_try_failure(self, monkeypatch):
        """Audit 2026-05-26 — code-review follow-up: a failure that
        fires *after* the staging table has been created (e.g.
        mid-chunk-insert) must (a) leave aircraft_db intact, and (b)
        drop the staging table so the next run is not confused by
        leftovers.

        Failure is injected via the min-ratio check, which raises
        RuntimeError from inside the try block after the staging
        INSERTs complete. The except handler should then drop
        aircraft_db_new.
        """
        from readsbstats import config
        conn = self.conn
        # Seed 100 existing rows so the min-ratio check has something
        # to reject against.
        for i in range(100):
            conn.execute(
                "INSERT INTO aircraft_db (icao_hex, registration, type_code, type_desc, flags) "
                f"VALUES ('aa{i:04x}', 'OLD{i}', 'A320', '', 0)"
            )
        conn.commit()
        monkeypatch.setattr(config, "AIRCRAFT_DB_MIN_RATIO", 0.8)

        # Import only 10 rows — 10% of previous, well below 0.8 floor.
        monkeypatch.setattr(db_updater, "_fetch", lambda url: _aircraft_gz(
            *[[f"48{i:04x}", f"NEW{i}", "B738", "0", ""] for i in range(10)]
        ))

        with pytest.raises(RuntimeError, match="swap refused"):
            db_updater.update_aircraft_db(conn)

        # aircraft_db intact at original count.
        assert conn.execute("SELECT COUNT(*) FROM aircraft_db").fetchone()[0] == 100
        # Staging table cleaned up (this is the path the original
        # test claimed to verify but never reached).
        staging = conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name='aircraft_db_new'"
        ).fetchall()
        assert staging == [], (
            "staging table aircraft_db_new must be dropped after a "
            "min-ratio refusal"
        )

    def test_cleanup_failure_does_not_mask_original_error(self, monkeypatch):
        """If both ROLLBACK and the staging-table DROP fail while handling a
        swap refusal, the ORIGINAL RuntimeError must still propagate (not the
        sqlite3.Error from the cleanup), and both cleanup steps were tried."""
        conn = self.conn
        for i in range(100):
            conn.execute(
                "INSERT INTO aircraft_db (icao_hex, registration, type_code, type_desc, flags) "
                f"VALUES ('aa{i:04x}', 'OLD{i}', 'A320', '', 0)"
            )
        conn.commit()
        monkeypatch.setattr(config, "AIRCRAFT_DB_MIN_RATIO", 0.8)
        monkeypatch.setattr(db_updater, "_fetch", lambda url: _aircraft_gz(
            *[[f"48{i:04x}", f"NEW{i}", "B738", "0", ""] for i in range(10)]
        ))
        proxy = _CleanupFailingConn(conn, "aircraft_db_new")

        with pytest.raises(RuntimeError, match="swap refused"):
            db_updater.update_aircraft_db(proxy)

        assert proxy.rollback_attempted
        assert proxy.cleanup_drop_attempted
        # Real rollback now (the proxy swallowed ours): the live table is intact.
        conn.rollback()
        assert conn.execute("SELECT COUNT(*) FROM aircraft_db").fetchone()[0] == 100

    def test_recovery_restores_aircraft_db_old_after_interrupted_swap(
        self, monkeypatch
    ):
        """Audit 2026-05-26 — code-review follow-up: if the process
        died between the two RENAMEs, ``aircraft_db`` is absent and
        ``aircraft_db_old`` is the only surviving copy. The next call
        to update_aircraft_db must restore it via
        ``_recover_aborted_swap`` before any other work.
        """
        conn = self.conn
        # Simulate post-step-3-pre-step-4 state: aircraft_db_old has
        # the data, aircraft_db is gone, aircraft_db_new doesn't
        # exist (was renamed but the rename didn't happen).
        conn.execute("ALTER TABLE aircraft_db RENAME TO aircraft_db_old")
        conn.execute(
            "INSERT INTO aircraft_db_old "
            "(icao_hex, registration, type_code, type_desc, flags) "
            "VALUES ('aaaaaa', 'RESTORED', 'A320', '', 0)"
        )
        conn.commit()

        monkeypatch.setattr(db_updater, "_fetch", lambda url: _aircraft_gz(
            ["488001", "SP-NEW", "B738", "0", ""],
        ))
        # Successful run: the recovery should put aircraft_db back
        # before the run starts, the new import replaces it, and the
        # 'RESTORED' row is gone because the new dataset is canonical.
        db_updater.update_aircraft_db(conn)

        names = {
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name LIKE 'aircraft_db%'"
            ).fetchall()
        }
        assert names == {"aircraft_db"}, (
            f"recovery + swap should leave only aircraft_db; got {names}"
        )

    def test_recovery_drops_stale_aircraft_db_new(self, monkeypatch):
        """Audit 2026-05-26 — code-review follow-up: a leftover
        aircraft_db_new from a previous crashed build must not
        contaminate the next run."""
        conn = self.conn
        conn.execute(
            "CREATE TABLE aircraft_db_new ("
            "icao_hex TEXT PRIMARY KEY, registration TEXT, type_code TEXT, "
            "type_desc TEXT, flags INTEGER DEFAULT 0)"
        )
        conn.execute(
            "INSERT INTO aircraft_db_new VALUES ('deaddd', 'STALE', '', '', 0)"
        )
        conn.commit()

        # Recovery alone, without running the full update.
        db_updater._recover_aborted_swap(conn)
        names = {
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name LIKE 'aircraft_db%'"
            ).fetchall()
        }
        assert "aircraft_db_new" not in names
        assert "aircraft_db" in names  # original untouched

    def test_relative_size_floor_refuses_drastic_shrink(self, monkeypatch):
        """Audit 2026-05-26: refuse a swap whose new row count is below
        AIRCRAFT_DB_MIN_RATIO × prev_count. Protects against truncated
        upstream downloads that would otherwise wipe most of the DB."""
        from readsbstats import config
        conn = self.conn
        # Seed 10 existing rows; we'll then try to import 3 rows (30%) which
        # is well below the 80% floor.
        for i in range(10):
            conn.execute(
                "INSERT INTO aircraft_db (icao_hex, registration, type_code, type_desc, flags) "
                f"VALUES ('00{i:04x}', 'REG{i}', 'A320', '', 0)"
            )
        conn.commit()
        monkeypatch.setattr(config, "AIRCRAFT_DB_MIN_RATIO", 0.8)

        monkeypatch.setattr(db_updater, "_fetch", lambda url: _aircraft_gz(
            ["488001", "SP-1", "B738", "0", ""],
            ["488002", "SP-2", "B738", "0", ""],
            ["488003", "SP-3", "B738", "0", ""],
        ))
        with pytest.raises(RuntimeError, match="truncated"):
            db_updater.update_aircraft_db(conn)

        # Original 10 rows intact.
        n = conn.execute("SELECT COUNT(*) FROM aircraft_db").fetchone()[0]
        assert n == 10

    def test_first_ever_import_skips_size_check(self, monkeypatch):
        """When aircraft_db is empty (prev_count == 0), import succeeds
        no matter how few rows the upstream provides — there's nothing
        to compare against."""
        from readsbstats import config
        conn = self.conn
        # aircraft_db is empty (make_db seeded nothing).
        monkeypatch.setattr(config, "AIRCRAFT_DB_MIN_RATIO", 0.8)
        monkeypatch.setattr(db_updater, "_fetch", lambda url: _aircraft_gz(
            ["488001", "SP-1", "B738", "0", ""],
        ))
        assert db_updater.update_aircraft_db(conn) == 1
        assert conn.execute("SELECT COUNT(*) FROM aircraft_db").fetchone()[0] == 1

    def test_utf8_bom_stripped_from_first_row(self, monkeypatch):
        """BUG-17 (Audit 2026-06-06): if tar1090-db ever emits a UTF-8 BOM,
        the gzip text stream must strip it (encoding='utf-8-sig'). Otherwise
        the first row's ICAO is prefixed with U+FEFF, fails the 6-char hex
        check, and is silently dropped."""
        conn = self.conn
        # Build a gzip whose decompressed bytes start with the UTF-8 BOM.
        text = "488001;SP-ABC;B738;0;BOEING 737-800"
        buf = io.BytesIO()
        with gzip.open(buf, "wb") as gz:
            gz.write(b"\xef\xbb\xbf" + text.encode("utf-8"))
        monkeypatch.setattr(db_updater, "_fetch", lambda url: buf.getvalue())

        assert db_updater.update_aircraft_db(conn) == 1
        row = conn.execute(
            "SELECT icao_hex, registration FROM aircraft_db"
        ).fetchone()
        assert row["icao_hex"] == "488001"
        assert row["registration"] == "SP-ABC"

    def test_cache_cleared_immediately_after_write(self, monkeypatch):
        # Audit-13 A13-018: enrichment cache used to be cleared only at
        # the end of main() — a stale-cache window opened between the
        # aircraft_db write and the run-end clear. Now cleared per step.
        from readsbstats import enrichment
        conn = self.conn
        monkeypatch.setattr(db_updater, "_fetch", lambda url: _aircraft_gz(
            ["488001", "SP-NEW", "B738", "0", ""],
        ))
        # Prime the cache (with a missing hex → cached as None).
        enrichment.lookup_aircraft(conn, "488001")
        hit_before, _ = enrichment._aircraft_cache.get_cached("488001")
        assert hit_before is True  # primed
        # Run the update — cache must be cleared.
        db_updater.update_aircraft_db(conn)
        hit_after, _ = enrichment._aircraft_cache.get_cached("488001")
        assert hit_after is False  # post-clear, key absent


# ---------------------------------------------------------------------------
# update_airlines_db
# ---------------------------------------------------------------------------

class TestUpdateAirlinesDb:
    # Row order: id, name, alias, iata, icao, callsign, country, active

    @pytest.fixture(autouse=True)
    def setup(self):
        self.conn = make_db()
        yield
        self.conn.close()

    def test_valid_row_inserted(self, monkeypatch):
        conn = self.conn
        monkeypatch.setattr(db_updater, "_fetch", lambda url: _airlines_csv(
            ["1", "LOT Polish Airlines", r"\N", "LO", "LOT", "LOT", "Poland", "Y"],
        ))
        count = db_updater.update_airlines_db(conn)
        assert count == 1
        row = conn.execute("SELECT * FROM airlines WHERE icao_code='LOT'").fetchone()
        assert row["name"] == "LOT Polish Airlines"
        assert row["country"] == "Poland"
        assert row["active"] == 1

    def test_inactive_airline_stored_with_zero_flag(self, monkeypatch):
        conn = self.conn
        monkeypatch.setattr(db_updater, "_fetch", lambda url: _airlines_csv(
            ["1", "Old Airline", r"\N", "OA", "OAL", "OAL", "Poland", "N"],
        ))
        db_updater.update_airlines_db(conn)
        row = conn.execute("SELECT active FROM airlines WHERE icao_code='OAL'").fetchone()
        assert row["active"] == 0

    def test_returns_the_number_of_airlines_stored(self, monkeypatch):
        """Two lines with one code are one airline."""
        monkeypatch.setattr(db_updater, "_fetch", lambda url: _airlines_csv(
            ["1", "First", r"\N", "LO", "LOT", "LOT", "Poland", "N"],
            ["2", "Second", r"\N", "LO", "LOT", "LOT", "Poland", "Y"],
        ))
        assert db_updater.update_airlines_db(self.conn) == 1

    def test_null_icao_code_skipped(self, monkeypatch):
        conn = self.conn
        monkeypatch.setattr(db_updater, "_fetch", lambda url: _airlines_csv(
            ["1", "Unknown", r"\N", r"\N", r"\N", r"\N", r"\N", "Y"],
        ))
        assert db_updater.update_airlines_db(conn) == 0

    def test_short_icao_code_skipped(self, monkeypatch):
        conn = self.conn
        monkeypatch.setattr(db_updater, "_fetch", lambda url: _airlines_csv(
            ["1", "Bad Airline", r"\N", "BA", "BA", "BA", "UK", "Y"],  # 2-char ICAO
        ))
        assert db_updater.update_airlines_db(conn) == 0

    def test_null_country_stored_as_null(self, monkeypatch):
        conn = self.conn
        monkeypatch.setattr(db_updater, "_fetch", lambda url: _airlines_csv(
            ["1", "Test Air", r"\N", "TA", "TST", "TST", r"\N", "Y"],
        ))
        db_updater.update_airlines_db(conn)
        row = conn.execute("SELECT country FROM airlines WHERE icao_code='TST'").fetchone()
        assert row["country"] is None

    def test_null_iata_stored_as_null(self, monkeypatch):
        conn = self.conn
        monkeypatch.setattr(db_updater, "_fetch", lambda url: _airlines_csv(
            ["1", "Test Air", r"\N", r"\N", "TST", "TST", "Poland", "Y"],
        ))
        db_updater.update_airlines_db(conn)
        row = conn.execute("SELECT iata_code FROM airlines WHERE icao_code='TST'").fetchone()
        assert row["iata_code"] is None

    def test_empty_name_skipped(self, monkeypatch):
        conn = self.conn
        monkeypatch.setattr(db_updater, "_fetch", lambda url: _airlines_csv(
            ["1", "", r"\N", "LO", "LOT", "LOT", "Poland", "Y"],
        ))
        assert db_updater.update_airlines_db(conn) == 0

    def test_replaces_previous_data_on_reimport(self, monkeypatch):
        conn = self.conn
        monkeypatch.setattr(db_updater, "_fetch", lambda url: _airlines_csv(
            ["1", "LOT Polish Airlines", r"\N", "LO", "LOT", "LOT", "Poland", "Y"],
        ))
        db_updater.update_airlines_db(conn)

        monkeypatch.setattr(db_updater, "_fetch", lambda url: _airlines_csv(
            ["1", "Ryanair", r"\N", "FR", "RYR", "RYANAIR", "Ireland", "Y"],
        ))
        db_updater.update_airlines_db(conn)

        assert conn.execute("SELECT COUNT(*) FROM airlines WHERE icao_code='LOT'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM airlines WHERE icao_code='RYR'").fetchone()[0] == 1

    def test_short_row_skipped(self, monkeypatch):
        conn = self.conn
        # Row with fewer than 8 fields
        monkeypatch.setattr(db_updater, "_fetch", lambda url: b'"1","Short","Row"')
        assert db_updater.update_airlines_db(conn) == 0

    # PY-7 (Audit 2026-05-31): airlines updater now uses a staging table +
    # min-ratio guard, mirroring update_aircraft_db. A truncated upstream
    # response that parses to far fewer rows than the existing table must
    # NOT wipe out useful airline data.

    def test_truncated_upstream_refused_zero_rows(self, monkeypatch):
        """If an upstream parses to zero rows AND we already have airlines
        cached, the swap must be refused and old rows must survive."""
        from readsbstats import config
        conn = self.conn
        # Seed 10 existing airlines.
        for i in range(10):
            conn.execute(
                "INSERT INTO airlines (icao_code, name, iata_code, country, active) "
                f"VALUES ('A{i:02d}', 'Airline {i}', 'AI', 'Country', 1)"
            )
        conn.commit()
        monkeypatch.setattr(config, "AIRLINES_DB_MIN_RATIO", 0.8)

        # Upstream returns nothing parseable.
        monkeypatch.setattr(db_updater, "_fetch", lambda url: b"")
        with pytest.raises(RuntimeError):
            db_updater.update_airlines_db(conn)

        # All 10 originals intact.
        n = conn.execute("SELECT COUNT(*) FROM airlines").fetchone()[0]
        assert n == 10

    def test_truncated_upstream_refused_below_ratio(self, monkeypatch):
        """A parse that yields fewer than AIRLINES_DB_MIN_RATIO × prev rows
        is refused (and originals preserved)."""
        from readsbstats import config
        conn = self.conn
        for i in range(10):
            conn.execute(
                "INSERT INTO airlines (icao_code, name, iata_code, country, active) "
                f"VALUES ('A{i:02d}', 'Airline {i}', 'AI', 'Country', 1)"
            )
        conn.commit()
        monkeypatch.setattr(config, "AIRLINES_DB_MIN_RATIO", 0.8)

        # Upstream parses to 3 rows (30%), below the 80% floor.
        monkeypatch.setattr(db_updater, "_fetch", lambda url: _airlines_csv(
            ["1", "Air One",   r"\N", "A1", "ON1", "ON1", "Poland",  "Y"],
            ["2", "Air Two",   r"\N", "A2", "ON2", "ON2", "France",  "Y"],
            ["3", "Air Three", r"\N", "A3", "ON3", "ON3", "Germany", "Y"],
        ))
        with pytest.raises(RuntimeError, match="truncated"):
            db_updater.update_airlines_db(conn)

        # Originals preserved, the 3 candidate rows were never committed.
        n = conn.execute("SELECT COUNT(*) FROM airlines").fetchone()[0]
        assert n == 10
        assert conn.execute(
            "SELECT COUNT(*) FROM airlines WHERE icao_code IN ('ON1','ON2','ON3')"
        ).fetchone()[0] == 0

    def test_swapped_airlines_keeps_canonical_constraints(self, monkeypatch):
        """F03 (Audit 2026-06-06): the airlines_new staging DDL must match
        the canonical airlines schema (name TEXT NOT NULL, active INTEGER
        DEFAULT 1). After the swap the staging schema becomes canonical, so a
        looser DDL silently relaxes the NOT NULL / DEFAULT constraints."""
        conn = self.conn
        monkeypatch.setattr(db_updater, "_fetch", lambda url: _airlines_csv(
            ["1", "LOT Polish Airlines", r"\N", "LO", "LOT", "LOT", "Poland", "Y"],
        ))
        db_updater.update_airlines_db(conn)

        info = {
            r["name"]: r for r in conn.execute("PRAGMA table_info('airlines')")
        }
        assert info["name"]["notnull"] == 1, (
            "airlines.name must remain NOT NULL after the swap"
        )
        assert str(info["active"]["dflt_value"]) == "1", (
            "airlines.active must keep DEFAULT 1 after the swap; "
            f"got {info['active']['dflt_value']!r}"
        )

    def test_swap_refusal_rolls_back_and_drops_staging(self, monkeypatch):
        """A truncated upstream is refused, the old airlines survive and the
        airlines_new staging table is gone."""
        conn = self.conn
        conn.execute("DELETE FROM airlines")
        for i in range(10):
            conn.execute(
                "INSERT INTO airlines (icao_code, name, iata_code, country, active) "
                "VALUES (?, ?, NULL, 'Poland', 1)", (f"A{i:02d}", f"Old {i}"))
        conn.commit()
        monkeypatch.setattr(config, "AIRLINES_DB_MIN_RATIO", 0.8)
        monkeypatch.setattr(db_updater, "_fetch", lambda url: _airlines_csv(
            ["1", "LOT Polish Airlines", r"\N", "LO", "LOT", "LOT", "Poland", "Y"],
        ))
        with pytest.raises(RuntimeError, match="airlines swap refused"):
            db_updater.update_airlines_db(conn)
        assert conn.execute("SELECT COUNT(*) FROM airlines").fetchone()[0] == 10
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name IN ('airlines_new','airlines_old')"
        ).fetchall() == []

    def test_cleanup_failure_does_not_mask_original_error(self, monkeypatch):
        """ROLLBACK and the staging DROP both failing while handling a refusal
        must not replace the original RuntimeError."""
        conn = self.conn
        conn.execute("DELETE FROM airlines")
        for i in range(10):
            conn.execute(
                "INSERT INTO airlines (icao_code, name, iata_code, country, active) "
                "VALUES (?, ?, NULL, 'Poland', 1)", (f"A{i:02d}", f"Old {i}"))
        conn.commit()
        monkeypatch.setattr(config, "AIRLINES_DB_MIN_RATIO", 0.8)
        monkeypatch.setattr(db_updater, "_fetch", lambda url: _airlines_csv(
            ["1", "LOT Polish Airlines", r"\N", "LO", "LOT", "LOT", "Poland", "Y"],
        ))
        proxy = _CleanupFailingConn(conn, "airlines_new")

        with pytest.raises(RuntimeError, match="airlines swap refused"):
            db_updater.update_airlines_db(proxy)

        assert proxy.rollback_attempted
        assert proxy.cleanup_drop_attempted
        conn.rollback()
        assert conn.execute("SELECT COUNT(*) FROM airlines").fetchone()[0] == 10

    def test_first_ever_airlines_import_skips_ratio_check(self, monkeypatch):
        """When the airlines table is empty (prev_count == 0), import
        succeeds regardless of row count — nothing to compare against."""
        from readsbstats import config
        conn = self.conn
        # Make sure airlines is empty.
        conn.execute("DELETE FROM airlines")
        conn.commit()
        monkeypatch.setattr(config, "AIRLINES_DB_MIN_RATIO", 0.8)

        monkeypatch.setattr(db_updater, "_fetch", lambda url: _airlines_csv(
            ["1", "LOT Polish Airlines", r"\N", "LO", "LOT", "LOT", "Poland", "Y"],
        ))
        assert db_updater.update_airlines_db(conn) == 1
        assert conn.execute("SELECT COUNT(*) FROM airlines").fetchone()[0] == 1



# ---------------------------------------------------------------------------
# backfill_flights
# ---------------------------------------------------------------------------

class TestBackfillFlights:
    @pytest.fixture(autouse=True)
    def setup(self):
        self.conn = make_db()
        yield
        self.conn.close()

    def _insert_flight(self, conn, icao, registration=None, aircraft_type=None):
        conn.execute(
            """INSERT INTO flights
               (icao_hex, registration, aircraft_type, first_seen, last_seen, total_positions)
               VALUES (?,?,?,1000000,1003600,10)""",
            (icao, registration, aircraft_type),
        )
        conn.commit()

    def test_fills_missing_registration_and_type(self):
        conn = self.conn
        conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code) VALUES ('488001','SP-ABC','B738')"
        )
        self._insert_flight(conn, "488001")
        updated = db_updater.backfill_flights(conn)
        assert updated == 1
        row = conn.execute("SELECT registration, aircraft_type FROM flights WHERE icao_hex='488001'").fetchone()
        assert row["registration"] == "SP-ABC"
        assert row["aircraft_type"] == "B738"

    def test_does_not_overwrite_existing_registration(self):
        conn = self.conn
        conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code) VALUES ('488001','SP-NEW','B738')"
        )
        self._insert_flight(conn, "488001", registration="SP-OLD")
        db_updater.backfill_flights(conn)
        row = conn.execute("SELECT registration FROM flights WHERE icao_hex='488001'").fetchone()
        assert row["registration"] == "SP-OLD"

    def test_does_not_overwrite_existing_type(self):
        conn = self.conn
        conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code) VALUES ('488001','SP-ABC','A320')"
        )
        self._insert_flight(conn, "488001", aircraft_type="B738")
        db_updater.backfill_flights(conn)
        row = conn.execute("SELECT aircraft_type FROM flights WHERE icao_hex='488001'").fetchone()
        assert row["aircraft_type"] == "B738"

    def test_no_aircraft_db_match_unchanged(self):
        conn = self.conn
        self._insert_flight(conn, "ffffff")
        updated = db_updater.backfill_flights(conn)
        assert updated == 0

    def test_multiple_flights_same_icao_all_filled(self):
        conn = self.conn
        conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code) VALUES ('488001','SP-ABC','B738')"
        )
        self._insert_flight(conn, "488001")
        conn.execute(
            """INSERT INTO flights
               (icao_hex, first_seen, last_seen, total_positions)
               VALUES ('488001', 2000000, 2003600, 5)"""
        )
        conn.commit()
        updated = db_updater.backfill_flights(conn)
        assert updated == 2

    def test_noop_when_flight_missing_reg_but_db_has_no_reg(self):
        """Flight has a type but no registration; aircraft_db row has a type but
        no registration -> nothing to fill, so nothing is rewritten (A2612-13)."""
        conn = self.conn
        conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code) VALUES ('488001',NULL,'B738')"
        )
        self._insert_flight(conn, "488001", aircraft_type="B738")
        assert db_updater.backfill_flights(conn) == 0

    def test_noop_when_both_sides_have_neither(self):
        conn = self.conn
        conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code) VALUES ('488001',NULL,NULL)"
        )
        self._insert_flight(conn, "488001")
        assert db_updater.backfill_flights(conn) == 0

    def test_fills_only_the_column_aircraft_db_can_supply(self):
        conn = self.conn
        conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code) VALUES ('488001','SP-ABC',NULL)"
        )
        self._insert_flight(conn, "488001")
        assert db_updater.backfill_flights(conn) == 1
        row = conn.execute("SELECT registration, aircraft_type FROM flights WHERE icao_hex='488001'").fetchone()
        assert row["registration"] == "SP-ABC"
        assert row["aircraft_type"] is None


# ---------------------------------------------------------------------------
# _fetch()
# ---------------------------------------------------------------------------

class TestFetch:
    def test_fetch_returns_bytes(self, monkeypatch):
        """db_updater._fetch goes through http_safe.safe_urlopen — patch its
        opener and bypass DNS validation."""
        from readsbstats import http_safe

        class FakeResp:
            url = "https://raw.githubusercontent.com/example/data"
            headers = {}
            def read(self, _max): return b"hello"
            def __enter__(self): return self
            def __exit__(self, *a): pass

        # Phase 9 redesign: safe_urlopen builds a fresh opener per call.
        # Bypass resolve+validate (`_resolve_and_validate`) and replace the
        # opener factory with one that returns our FakeResp.
        import urllib.parse as _up
        monkeypatch.setattr(
            http_safe, "_resolve_and_validate",
            lambda url: (_up.urlparse(url), [
                (1, 1, 6, "", ("1.1.1.1", 443))
            ]),
        )
        def _fake_factory(parsed, target_ip, timeout):
            class _FakeOpener:
                def open(self, req, timeout=None):
                    return FakeResp()
            return _FakeOpener()
        monkeypatch.setattr(http_safe, "_build_pinned_opener", _fake_factory)
        result = db_updater._fetch("https://raw.githubusercontent.com/example/data")
        assert result == b"hello"

    def test_aircraft_url_is_direct_raw_githubusercontent(self):
        """The aircraft CSV URL must point at raw.githubusercontent.com so the
        SSRF-safe fetcher (which blocks redirects) can pull it without going
        through the github.com /raw/ → raw.githubusercontent.com 302."""
        assert db_updater.AIRCRAFT_CSV_URL.startswith(
            "https://raw.githubusercontent.com/"
        )


# ---------------------------------------------------------------------------
# main()
# ---------------------------------------------------------------------------

class TestMain:
    def test_main_success(self, monkeypatch, tmp_path):
        db_path = str(tmp_path / "test.db")
        database.init_db(db_path)
        conn = database.connect(db_path)
        calls = []
        monkeypatch.setattr(database, "init_db", lambda: calls.append("init_db"))
        monkeypatch.setattr(database, "connect", lambda: conn)
        monkeypatch.setattr(db_updater, "update_aircraft_db",
                            lambda c: calls.append(("aircraft", c)) or 0)
        monkeypatch.setattr(db_updater, "update_airlines_db",
                            lambda c: calls.append(("airlines", c)) or 0)
        monkeypatch.setattr(db_updater, "backfill_flights",
                            lambda c: calls.append(("backfill", c)) or 0)
        monkeypatch.setattr(db_updater.adsbx_enricher, "purge_stale_overrides",
                            lambda c, days: calls.append(("purge", c, days)) or 0)
        db_updater.main()  # should not raise
        assert calls == [
            "init_db",
            ("aircraft", conn),
            ("airlines", conn),
            ("backfill", conn),
            ("purge", conn, config.ADSBX_OVERRIDES_TTL_DAYS),
        ]
        # main() owns the connection and must close it on the way out
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")

    def test_main_failure_exits(self, monkeypatch, tmp_path):
        db_path = str(tmp_path / "test.db")
        database.init_db(db_path)
        conn = database.connect(db_path)
        monkeypatch.setattr(database, "init_db", lambda: None)
        monkeypatch.setattr(database, "connect", lambda: conn)

        def boom(c):
            raise RuntimeError("boom")

        monkeypatch.setattr(db_updater, "update_aircraft_db", boom)
        with pytest.raises(SystemExit) as exc_info:
            db_updater.main()
        assert exc_info.value.code == 1

    def test_main_does_not_write_to_an_unchecked_database(self, monkeypatch, tmp_path, caplog):
        """The collector refused a damaged database and stays stopped. The weekly
        update must not write to it either."""
        db_path = tmp_path / "history.db"
        database.init_db(str(db_path))
        before = db_path.read_bytes()
        (tmp_path / collector._SENTINEL.name).touch()
        monkeypatch.setattr(config, "DB_PATH", str(db_path))
        touched = []
        for name in ("init_db", "connect"):
            monkeypatch.setattr(database, name, lambda *a, n=name: touched.append(n))
        with caplog.at_level("ERROR"), pytest.raises(SystemExit) as exc_info:
            db_updater.main()
        assert exc_info.value.code == 1
        assert touched == [] and db_path.read_bytes() == before
        assert "not shut down cleanly" in caplog.text

# ---------------------------------------------------------------------------
# Audit-13 Phase 6: direct tests for _parse_aircraft_csv_row
#
# Pulled out of the update_aircraft_db full-flow test so the parser's
# row-level behaviour (ICAO validation, missing/extra columns, flags
# binary parsing) can be exercised in isolation.
# ---------------------------------------------------------------------------

class TestAtomicSwap:
    """BE-2 — the rename-rename-drop swap is wrapped in a single transaction.

    These need a *real on-disk* DB (not in-memory make_db) because WAL and
    crash-rollback semantics don't reproduce on `:memory:`.
    """

    def _file_db(self, path: str, n_rows: int) -> sqlite3.Connection:
        conn = database.connect(path)
        conn.executescript(database.DDL)
        database._migrate(conn)
        for i in range(n_rows):
            conn.execute(
                "INSERT INTO aircraft_db "
                "(icao_hex, registration, type_code, type_desc, flags) "
                f"VALUES ('00{i:04x}', 'OLD{i}', 'A320', '', 0)"
            )
        conn.commit()
        return conn

    def test_crash_between_renames_leaves_aircraft_db_intact(self, monkeypatch, tmp_path):
        """A failure during the swap rolls the whole transaction back, so
        `aircraft_db` is never left absent (old non-transactional code left
        it renamed away to aircraft_db_old)."""
        db_path = str(tmp_path / "swap.db")
        conn = self._file_db(db_path, 50)

        class _FailOnSecondRename:
            """Raise on `aircraft_db_new RENAME TO aircraft_db` (the 2nd rename)."""
            def __init__(self, c):
                self._c = c
            def execute(self, sql, *a):
                if "aircraft_db_new RENAME TO aircraft_db" in sql:
                    raise sqlite3.OperationalError("simulated crash mid-swap")
                return self._c.execute(sql, *a)
            def executemany(self, sql, seq):
                return self._c.executemany(sql, seq)
            def __enter__(self):
                return self._c.__enter__()
            def __exit__(self, *a):
                return self._c.__exit__(*a)
            def __getattr__(self, name):
                return getattr(self._c, name)

        proxy = _FailOnSecondRename(conn)
        monkeypatch.setattr(db_updater, "_fetch", lambda url: _aircraft_gz(
            *[[f"48{i:04x}", f"NEW{i}", "B738", "0", ""] for i in range(50)]
        ))

        with pytest.raises(sqlite3.OperationalError, match="simulated crash"):
            db_updater.update_aircraft_db(proxy)

        # aircraft_db still present with the ORIGINAL data — the renames
        # rolled back wholesale.
        names = {
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name LIKE 'aircraft_db%'"
            ).fetchall()
        }
        assert "aircraft_db_new" not in names, (
            f"staging table leaked after rollback; got {names}"
        )
        assert names == {"aircraft_db"}, f"expected only aircraft_db; got {names}"
        assert conn.execute("SELECT COUNT(*) FROM aircraft_db").fetchone()[0] == 50
        assert conn.execute(
            "SELECT registration FROM aircraft_db WHERE icao_hex='000000'"
        ).fetchone()[0] == "OLD0"
        conn.close()

    @pytest.mark.parametrize("wait_ms, blocked", [(50, True), (10_000, False)])
    def test_concurrent_writer_fails_fast_or_waits(self, monkeypatch, tmp_path, wait_ms, blocked):
        """A26-FU-2: a collector that writes while the swap holds the write
        lock either gives up after its own busy_timeout or gets its turn after
        the swap. Nothing it wrote is lost and the swap does not suffer."""
        import threading
        db_path = str(tmp_path / "swap.db")
        conn = self._file_db(db_path, 40)
        insert = "INSERT INTO flights (icao_hex, first_seen, last_seen) VALUES (?, 1, 2)"
        lock_held, done, result = threading.Event(), threading.Event(), []

        def collector_writes():
            other = database.connect(db_path)
            other.execute(f"PRAGMA busy_timeout = {wait_ms}")
            with other:
                other.execute(insert, ("aaaaaa",))      # before the swap
            lock_held.wait(10)
            t0 = time.monotonic()
            try:
                with other:
                    other.execute(insert, ("bbbbbb",))
                result.append("written")
            except sqlite3.OperationalError as exc:
                result.append(str(exc))
            result.append(time.monotonic() - t0)
            other.close()
            done.set()

        writer = threading.Thread(target=collector_writes)
        real_parse, seen = db_updater._parse_aircraft_csv_row, []

        def parse(parts):       # runs inside the swap transaction
            if not seen:
                lock_held.set()
                # Keep the lock until the other writer has given up, or give it
                # time to start waiting.
                assert done.wait(10 if blocked else 0.3) == blocked
            seen.append(parts)
            return real_parse(parts)

        monkeypatch.setattr(db_updater, "_parse_aircraft_csv_row", parse)
        monkeypatch.setattr(db_updater, "_fetch", lambda url: _aircraft_gz(
            *[[f"48{i:04x}", f"NEW{i}", "B738", "0", ""] for i in range(40)]))
        writer.start()
        while conn.execute("SELECT COUNT(*) FROM flights").fetchone()[0] == 0:
            time.sleep(0.01)
        assert db_updater.update_aircraft_db(conn) == 40
        writer.join(15)
        assert not writer.is_alive()

        outcome, waited = result
        flights = [r[0] for r in conn.execute("SELECT icao_hex FROM flights ORDER BY id")]
        if blocked:
            assert "locked" in outcome and waited < 5
            assert flights == ["aaaaaa"]
        else:
            assert outcome == "written" and waited >= 0.2
            assert flights == ["aaaaaa", "bbbbbb"]
        assert conn.execute(
            "SELECT COUNT(*) FROM aircraft_db WHERE registration LIKE 'NEW%'").fetchone()[0] == 40
        conn.close()

    def test_concurrent_reader_never_sees_missing_table(self, monkeypatch, tmp_path):
        """A second connection reading mid-swap always sees `aircraft_db`
        (the old snapshot while the writer's transaction is open, the new
        one after commit)."""
        db_path = str(tmp_path / "swap.db")
        writer = self._file_db(db_path, 40)
        reader = database.connect(db_path)

        observed: list[int] = []

        class _ObserveAfterFirstRename:
            def __init__(self, c):
                self._c = c
                self._fired = False
            def execute(self, sql, *a):
                cur = self._c.execute(sql, *a)
                if not self._fired and "aircraft_db RENAME TO aircraft_db_old" in sql:
                    self._fired = True
                    # Writer's BEGIN IMMEDIATE txn is open and uncommitted.
                    observed.append(
                        reader.execute("SELECT COUNT(*) FROM aircraft_db").fetchone()[0]
                    )
                return cur
            def executemany(self, sql, seq):
                return self._c.executemany(sql, seq)
            def __enter__(self):
                return self._c.__enter__()
            def __exit__(self, *a):
                return self._c.__exit__(*a)
            def __getattr__(self, name):
                return getattr(self._c, name)

        proxy = _ObserveAfterFirstRename(writer)
        monkeypatch.setattr(db_updater, "_fetch", lambda url: _aircraft_gz(
            *[[f"48{i:04x}", f"NEW{i}", "B738", "0", ""] for i in range(40)]
        ))

        db_updater.update_aircraft_db(proxy)

        assert observed == [40], (
            "reader during the open swap txn must see the old 40-row table, "
            f"got {observed}"
        )
        # After commit the reader sees the new dataset (same count here, but
        # fresh data) without ever hitting `no such table`.
        assert reader.execute("SELECT COUNT(*) FROM aircraft_db").fetchone()[0] == 40
        assert reader.execute(
            "SELECT registration FROM aircraft_db WHERE icao_hex='480000'"
        ).fetchone()[0] == "NEW0"
        writer.close()
        reader.close()

    def test_type_code_index_survives_swap(self, monkeypatch, tmp_path):
        """F02 (Audit 2026-06-06): the idx_aircraft_db_type_code index
        (created in database._migrate) is dropped along with aircraft_db_old
        during the staging swap. It must be recreated after the swap so
        photo_sources.py's `photos JOIN aircraft_db ON type_code` JOIN stays
        indexed without waiting for a process restart.

        File-backed DB via _file_db (which runs _migrate, so the index is
        present going in) — matches the atomic-swap suite's semantics.
        """
        db_path = str(tmp_path / "swap.db")
        conn = self._file_db(db_path, 50)

        # Sanity: the index exists before the refresh (built by _migrate).
        idx_before = [
            r[1] for r in conn.execute("PRAGMA index_list('aircraft_db')")
        ]
        assert "idx_aircraft_db_type_code" in idx_before, (
            "precondition: _file_db should have built the type_code index"
        )

        monkeypatch.setattr(db_updater, "_fetch", lambda url: _aircraft_gz(
            *[[f"48{i:04x}", f"NEW{i}", "B738", "0", ""] for i in range(50)]
        ))
        assert db_updater.update_aircraft_db(conn) == 50

        idx_after = [
            r[1] for r in conn.execute("PRAGMA index_list('aircraft_db')")
        ]
        assert "idx_aircraft_db_type_code" in idx_after, (
            "idx_aircraft_db_type_code must be recreated after the swap; "
            f"got {idx_after}"
        )

        # And a type_code lookup still resolves against the new data.
        row = conn.execute(
            "SELECT icao_hex FROM aircraft_db WHERE type_code='B738' "
            "ORDER BY icao_hex LIMIT 1"
        ).fetchone()
        assert row is not None and row[0] == "480000"
        conn.close()

    def test_multi_chunk_build_swaps_all_rows(self, monkeypatch, tmp_path):
        """Exercise the in-loop chunked INSERT branch on a real file DB.

        Regression for the SQLite 3.45.x "no such table: aircraft_db_new"
        crash: when the CSV spanned more than one insert batch, the staging
        table created in a prior transaction was invisible to the next
        transaction's INSERT. The build now shares one transaction with the
        swap. Shrink the batch size so a handful of rows crosses it several
        times (3 full batches + a leftover)."""
        db_path = str(tmp_path / "swap.db")
        conn = self._file_db(db_path, 5)  # 5 OLD rows → prev_count 5
        monkeypatch.setattr(db_updater, "_INSERT_CHUNK", 3)
        monkeypatch.setattr(db_updater, "_fetch", lambda url: _aircraft_gz(
            *[[f"48{i:04x}", f"NEW{i}", "B738", "0", ""] for i in range(10)]
        ))

        assert db_updater.update_aircraft_db(conn) == 10

        names = {
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name LIKE 'aircraft_db%'"
            ).fetchall()
        }
        assert names == {"aircraft_db"}, f"leftover staging table: {names}"
        assert conn.execute("SELECT COUNT(*) FROM aircraft_db").fetchone()[0] == 10
        assert conn.execute(
            "SELECT registration FROM aircraft_db WHERE icao_hex='480009'"
        ).fetchone()[0] == "NEW9"
        # Old data fully replaced (the OLD rows used the '00xxxx' hex prefix).
        assert conn.execute(
            "SELECT COUNT(*) FROM aircraft_db WHERE registration LIKE 'OLD%'"
        ).fetchone()[0] == 0
        conn.close()


class TestParseAircraftCsvRow:
    def test_full_row(self):
        row = db_updater._parse_aircraft_csv_row(
            ["3c4b26", "D-AIBF", "A320", "1000", "AIRBUS A320"]
        )
        assert row is not None
        icao, reg, type_code, type_desc, flags = row
        assert icao == "3c4b26"
        assert reg == "D-AIBF"
        assert type_code == "A320"
        assert type_desc == "AIRBUS A320"
        # '1000' binary → military bit (LSB of FLAG_BITS is military)
        assert isinstance(flags, int)

    def test_empty_row_returns_none(self):
        assert db_updater._parse_aircraft_csv_row([]) is None

    def test_invalid_icao_returns_none(self):
        # Too short
        assert db_updater._parse_aircraft_csv_row(["abc"]) is None
        # Non-hex
        assert db_updater._parse_aircraft_csv_row(["zzzzzz"]) is None
        # Too long
        assert db_updater._parse_aircraft_csv_row(["3c4b261"]) is None

    def test_uppercase_icao_normalised(self):
        row = db_updater._parse_aircraft_csv_row(["3C4B26", "", "", "", ""])
        assert row is not None
        assert row[0] == "3c4b26"

    def test_missing_trailing_columns_default(self):
        # Only the ICAO is required; the rest default to empty / 0-flags.
        row = db_updater._parse_aircraft_csv_row(["3c4b26"])
        assert row is not None
        icao, reg, type_code, type_desc, flags = row
        assert icao == "3c4b26"
        assert reg is None
        assert type_code is None
        assert type_desc is None
        assert flags == 0

    def test_empty_string_fields_become_none(self):
        row = db_updater._parse_aircraft_csv_row(["3c4b26", "", "", "0", ""])
        assert row is not None
        icao, reg, type_code, type_desc, flags = row
        assert reg is None
        assert type_code is None
        assert type_desc is None

    def test_whitespace_stripped(self):
        row = db_updater._parse_aircraft_csv_row(
            ["  3c4b26  ", " D-AIBF ", " A320 ", "0", " AIRBUS "]
        )
        assert row is not None
        assert row[0] == "3c4b26"
        assert row[1] == "D-AIBF"
        assert row[2] == "A320"
        assert row[3] == "AIRBUS"

    def test_semicolon_delimiter_preserves_commas_in_type_desc(self):
        """CLAUDE.md gotcha: tar1090-db CSV is ';'-delimited, NOT comma. A
        type_desc containing a comma must survive intact end-to-end — a
        comma-configured reader would shear the row apart."""
        import csv
        line = "3c4b26;D-AIBF;A320;10;Airbus A320-211, twin-jet"
        parts = next(csv.reader([line], delimiter=";"))
        row = db_updater._parse_aircraft_csv_row(parts)
        assert row is not None
        icao, reg, type_code, type_desc, flags = row
        assert icao == "3c4b26"
        assert type_desc == "Airbus A320-211, twin-jet"
        assert flags == 1                       # '10' = military-only
        # Anti-regression: the same line through a comma reader is garbage.
        bad_parts = next(csv.reader([line], delimiter=","))
        assert db_updater._parse_aircraft_csv_row(bad_parts) is None


class TestParseFlags:
    """CLAUDE.md gotcha: the flags field is a BINARY STRING ('10' = military-
    only, '0001' = LADD-only) — parsing it as a number (int(s, 0) or int(s))
    would silently misclassify the whole aircraft_db."""

    def test_military_only(self):
        assert db_updater._parse_flags("10") == 1

    def test_ladd_only(self):
        assert db_updater._parse_flags("0001") == 8

    def test_military_and_interesting(self):
        assert db_updater._parse_flags("11") == 3

    def test_all_four_bits(self):
        assert db_updater._parse_flags("1111") == 15

    def test_empty_string_is_zero(self):
        assert db_updater._parse_flags("") == 0

    def test_non_binary_digit_is_zero(self):
        # '2' would be accepted by int() — the binary-string parser must not.
        assert db_updater._parse_flags("2") == 0

    def test_non_numeric_is_zero(self):
        assert db_updater._parse_flags("ab") == 0

    def test_extra_positions_ignored(self):
        # zip() truncates at the 4 known bits; unknown future bits are ignored.
        assert db_updater._parse_flags("11111") == 15

    def test_int_parse_would_misclassify(self):
        # The motivating bug: int('10') == 10 (PIA+interesting?!) while the
        # correct binary read is military-only == 1.
        assert db_updater._parse_flags("10") != int("10")

