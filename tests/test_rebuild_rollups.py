"""Tests for scripts/rebuild_rollups.py (audit A2611-10 repair tool)."""
import csv
import gzip
import sqlite3
import time
from pathlib import Path

import pytest

from readsbstats import database, rollups
from rebuild_rollups import main
from tests._helpers import insert_position

LOC = ["--lat", "52.0", "--lon", "21.0"]
RLAT, RLON = 52.0, 21.0
TODAY = int(time.time()) // 86400
FIRST = TODAY - 12          # first positions day (partial → always skipped)
WM = TODAY - 9              # backfill watermark: days <= WM are clean
D1, D2, D3 = TODAY - 8, TODAY - 6, TODAY - 4    # candidates; D2 inflated, D3 clean
EMPTY = TODAY - 5           # candidate day with no positions
OLD_FINE = TODAY - 7        # oldest day that still has fine rows (D1 < OLD_FINE)

PTS = [(10, 52.20, 21.00), (20, 52.20, 21.00), (30, 52.21, 21.30), (40, 51.50, 20.50)]


def _tables(conn):
    return (sorted(tuple(r) for r in conn.execute("SELECT * FROM grid_daily")),
            sorted(tuple(r) for r in conn.execute("SELECT * FROM coverage_daily")))


def _sum(conn, scale, day):
    return conn.execute(
        "SELECT COALESCE(SUM(w),0) FROM grid_daily WHERE scale=? AND day=?",
        (scale, day)).fetchone()[0]


class TestRebuildRollups:
    @pytest.fixture(autouse=True)
    def setup(self, tmp_path, monkeypatch):
        monkeypatch.delenv("RSBS_LAT", raising=False)
        monkeypatch.delenv("RSBS_LON", raising=False)
        self.path = str(tmp_path / "t.db")
        conn = database.connect(self.path)
        conn.executescript(database.DDL)
        database._migrate(conn)
        conn.execute("INSERT INTO flights (icao_hex, first_seen, last_seen) "
                     "VALUES ('abc123', 0, 0)")
        fid = conn.execute("SELECT id FROM flights").fetchone()[0]
        positioned = [FIRST, WM, D1, OLD_FINE, D2, D3, TODAY - 2, TODAY - 1, TODAY]
        for day in positioned:
            for off, lat, lon in PTS:
                insert_position(conn, fid, day * 86400 + off, lat=lat, lon=lon)
        conn.commit()
        # Rollups = clean build for every positioned day...
        for day in positioned:
            with conn:
                rollups.rebuild_day(conn, day, RLAT, RLON, replace=False)
        # ...then drop fine rows older than OLD_FINE (pruned) and inflate.
        conn.execute("DELETE FROM grid_daily WHERE scale = 100 AND day < ?", (OLD_FINE,))
        for day in (FIRST, WM, D1, D2, TODAY - 2, TODAY - 1, TODAY):
            for scale, lb, lob in ((10, 522, 210), (100, 5220, 2100)):
                if scale == 100 and day < OLD_FINE:
                    continue
                conn.execute("UPDATE grid_daily SET w = w + 5 WHERE scale=? AND day=? "
                             "AND lat_b=? AND lon_b=?", (scale, day, lb, lob))
            conn.execute("INSERT OR REPLACE INTO coverage_daily(day, bearing_b, max_nm) "
                         "VALUES (?, 200, 250.0)", (day,))
        # an orphan rollup day with no positions at all must survive
        conn.execute("INSERT INTO grid_daily(scale, day, lat_b, lon_b, w) "
                     "VALUES (10, ?, 1, 1, 42)", (EMPTY,))
        conn.execute("INSERT INTO meta(key, value) VALUES ('rollups_ready', '1')")
        conn.execute("INSERT INTO meta(key, value) VALUES "
                     "('rollups_backfill_done_through', ?)", (str(WM),))
        conn.commit()
        conn.close()
        self.tmp = tmp_path
        yield

    @pytest.fixture(autouse=True)
    def _no_sleep(self, monkeypatch):
        import rebuild_rollups
        monkeypatch.setattr(rebuild_rollups.time, "sleep", lambda s: None)

    def conn(self):
        return database.connect(self.path)

    # ---- dry run -------------------------------------------------------
    def test_dry_run_reports_and_writes_nothing(self, capsys):
        c = self.conn()
        before = _tables(c)
        c.close()
        assert main(["--db", self.path, *LOC]) == 0
        out = capsys.readouterr().out
        assert "coarse +5" in out                 # signed coarse delta
        assert "max_drop 250.0" in out            # largest coverage drop, nm
        for day in (D1, D2):
            assert _listed(out, day)
        assert not _listed(out, D3)        # clean day not listed
        c = self.conn()
        assert _tables(c) == before
        c.close()
        assert not list(self.tmp.glob("rollups-backup-*"))

    def test_dry_run_connection_is_read_only(self, monkeypatch):
        import rebuild_rollups
        seen = []
        real = sqlite3.connect

        def spy(target, *a, **kw):
            seen.append(str(target))
            return real(target, *a, **kw)

        monkeypatch.setattr(rebuild_rollups.sqlite3, "connect", spy)
        main(["--db", self.path, *LOC])
        assert any("mode=ro" in s for s in seen)

    def test_dry_run_reports_negative_delta(self, capsys):
        c = self.conn()
        c.execute("UPDATE grid_daily SET w = w - 1 WHERE scale=10 AND day=? "
                  "AND lat_b=522 AND lon_b=210", (D3,))
        c.commit()
        c.close()
        main(["--db", self.path, *LOC])
        out = capsys.readouterr().out
        assert _listed(out, D3) and "coarse -1" in out

    # ---- apply ---------------------------------------------------------
    def test_apply_rebuilds_only_eligible_days(self, capsys):
        c = self.conn()
        before = {d: _day_rows(c, d) for d in
                  (FIRST, WM, EMPTY, TODAY - 1, TODAY, D3)}
        c.close()
        assert main(["--db", self.path, *LOC, "--apply"]) == 0
        c = self.conn()
        # rebuilt: D1 (<OLD_FINE → coarse only), OLD_FINE (clean), D2 (fine too)
        for day in (D1, D2):
            st = rollups.day_stats(c, day, RLAT, RLON)
            assert _sum(c, 10, day) == st["coarse_sum"] == 4
            cov = dict(c.execute("SELECT bearing_b, max_nm FROM coverage_daily "
                                 "WHERE day=?", (day,)).fetchall())
            assert cov == pytest.approx(st["coverage"])
        assert _sum(c, 100, D2) == 4
        # untouched
        for day, rows in before.items():
            assert _day_rows(c, day) == rows, day
        c.close()

    def test_fine_rows_not_resurrected(self):
        main(["--db", self.path, *LOC, "--apply"])
        c = self.conn()
        assert _sum(c, 100, D1) == 0
        assert c.execute("SELECT MIN(day) FROM grid_daily WHERE scale=100").fetchone()[0] == OLD_FINE
        c.close()

    def test_second_dry_run_reports_nothing(self, capsys):
        main(["--db", self.path, *LOC, "--apply"])
        capsys.readouterr()
        assert main(["--db", self.path, *LOC]) == 0
        out = capsys.readouterr().out
        assert not _listed(out, D1) and not _listed(out, D2)
        assert "no differences" in out.lower()

    def test_backup_contains_exactly_replaced_rows(self, capsys):
        c = self.conn()
        expect = set()
        for day, scales in ((D1, (10,)), (D2, (10, 100)), (TODAY - 2, (10, 100))):
            for r in c.execute("SELECT scale, day, lat_b, lon_b, w FROM grid_daily "
                               "WHERE day=?", (day,)):
                if r[0] in scales:
                    expect.add(("grid_daily", str(r[0]), str(r[1]), str(r[2]),
                                str(r[3]), str(r[4]), "", ""))
            for r in c.execute("SELECT day, bearing_b, max_nm FROM coverage_daily "
                               "WHERE day=?", (day,)):
                expect.add(("coverage_daily", "", str(r[0]), "", "", "",
                            str(r[1]), str(r[2])))
        c.close()
        main(["--db", self.path, *LOC, "--apply"])
        files = list(self.tmp.glob("rollups-backup-*.csv.gz"))
        assert len(files) == 1
        assert str(files[0]) in capsys.readouterr().out
        with gzip.open(files[0], "rt", newline="") as fh:
            rows = list(csv.reader(fh))
        assert rows[0] == ["table", "scale", "day", "lat_b", "lon_b", "w",
                           "bearing_b", "max_nm"]
        assert len(rows) - 1 == len(expect)
        assert {tuple(r) for r in rows[1:]} == expect

    def test_no_fine_rows_at_all_never_rebuilds_fine(self):
        c = self.conn()
        c.execute("DELETE FROM grid_daily WHERE scale = 100")
        c.commit()
        c.close()
        main(["--db", self.path, *LOC, "--apply"])
        c = self.conn()
        assert c.execute("SELECT COUNT(*) FROM grid_daily WHERE scale = 100").fetchone()[0] == 0
        assert _sum(c, 10, D2) == 4
        c.close()

    def test_apply_reminds_about_map_caches(self, capsys):
        main(["--db", self.path, *LOC, "--apply"])
        assert "6 h" in capsys.readouterr().out

    def test_apply_with_nothing_to_do_writes_no_backup(self, capsys):
        main(["--db", self.path, *LOC, "--apply"])
        for f in self.tmp.glob("rollups-backup-*"):
            f.unlink()
        assert main(["--db", self.path, *LOC, "--apply"]) == 0
        assert not list(self.tmp.glob("rollups-backup-*"))

    # ---- --include-backfilled (A2611-R04) -------------------------------
    def test_include_backfilled_dry_run_lists_watermark_days(self, capsys):
        main(["--db", self.path, *LOC])
        default_out = capsys.readouterr().out
        assert not _listed(default_out, WM)
        assert main(["--db", self.path, *LOC, "--include-backfilled"]) == 0
        out = capsys.readouterr().out
        for day in (WM, D1, D2):
            assert _listed(out, day)
        assert not _listed(out, FIRST)     # first positions day stays excluded
        assert "backfilled" in out.lower()  # Safe range line says so
        assert f"Safe range: {rollups_date(FIRST + 1)}" in out

    def test_include_backfilled_apply_rebuilds_watermark_day(self):
        c = self.conn()
        first_before = _day_rows(c, FIRST)
        c.close()
        assert main(["--db", self.path, *LOC, "--apply",
                     "--include-backfilled"]) == 0
        c = self.conn()
        st = rollups.day_stats(c, WM, RLAT, RLON)
        assert _sum(c, 10, WM) == st["coarse_sum"] == 4
        cov = dict(c.execute("SELECT bearing_b, max_nm FROM coverage_daily "
                             "WHERE day=?", (WM,)).fetchall())
        assert cov == pytest.approx(st["coverage"])
        assert _sum(c, 10, D1) == 4 and _sum(c, 10, D2) == 4
        assert _day_rows(c, FIRST) == first_before   # still untouched (9)
        assert _sum(c, 10, FIRST) == 4 + 5
        c.close()

    def test_default_apply_leaves_watermark_day(self):
        main(["--db", self.path, *LOC, "--apply"])
        c = self.conn()
        assert _sum(c, 10, WM) == 4 + 5
        c.close()

    def test_since_before_watermark_clamped_only_without_flag(self, capsys):
        since = rollups_date(WM)
        main(["--db", self.path, *LOC, "--since", since, "--until", since])
        out = capsys.readouterr().out
        assert "clamp" in out.lower()
        assert not _listed(out, WM)
        main(["--db", self.path, *LOC, "--since", since, "--until", since,
              "--include-backfilled"])
        out = capsys.readouterr().out
        assert "clamp" not in out.lower()
        assert _listed(out, WM) and not _listed(out, D1)

    # ---- guards --------------------------------------------------------
    def test_refuses_without_location(self):
        with pytest.raises(SystemExit) as e:
            main(["--db", self.path])
        assert e.value.code == 2

    def test_location_from_env(self, monkeypatch, capsys):
        monkeypatch.setenv("RSBS_LAT", "52.0")
        monkeypatch.setenv("RSBS_LON", "21.0")
        assert main(["--db", self.path]) == 0
        assert "52.0" in capsys.readouterr().out

    def test_refuses_when_rollups_not_ready(self, capsys):
        c = self.conn()
        c.execute("DELETE FROM meta WHERE key='rollups_ready'")
        c.commit()
        c.close()
        assert main(["--db", self.path, *LOC, "--apply"]) != 0
        assert "not ready" in capsys.readouterr().err.lower()

    def test_no_watermark_uses_first_positions_day_plus_one(self, capsys):
        c = self.conn()
        c.execute("DELETE FROM meta WHERE key='rollups_backfill_done_through'")
        c.commit()
        c.close()
        main(["--db", self.path, *LOC, "--apply"])
        c = self.conn()
        # WM day (inflated, now eligible) is rebuilt; FIRST still untouched
        assert _sum(c, 10, WM) == 4
        assert _sum(c, 10, FIRST) == 4 + 5
        c.close()

    # ---- range ---------------------------------------------------------
    def test_since_until_narrow_range(self, capsys):
        main(["--db", self.path, *LOC, "--since", rollups_date(D2),
              "--until", rollups_date(D2)])
        out = capsys.readouterr().out
        assert _listed(out, D2) and not _listed(out, D1)

    def test_since_until_clamped_with_warning(self, capsys):
        assert main(["--db", self.path, *LOC, "--since", "2000-01-01",
                     "--until", "2999-12-31"]) == 0
        cap = capsys.readouterr()
        text = cap.out + cap.err
        assert "clamp" in text.lower()
        assert rollups_date(D1) in cap.out
        assert rollups_date(TODAY - 1) not in cap.out
        assert rollups_date(TODAY - 2) in cap.out   # upper bound is inclusive

    def test_empty_range_exits_zero(self, capsys):
        assert main(["--db", self.path, *LOC, "--since", rollups_date(D3),
                     "--until", rollups_date(D1)]) == 0
        assert "nothing" in capsys.readouterr().out.lower()

    def test_purge_during_apply_skips_newly_partial_day(self, monkeypatch, capsys):
        """A retention purge between the compare and the rebuild can cut the
        oldest candidate day short; rebuilding it would replace its rollups
        (the only record of the purged fixes) with partial counts. The bound
        and the diff are re-checked inside each day's write transaction."""
        import rebuild_rollups
        c = self.conn()
        before = _day_rows(c, D1)
        c.close()
        orig = rebuild_rollups._write_backup

        def backup_then_purge(conn, results, dest):
            path = orig(conn, results, dest)
            w = database.connect(self.path)   # the collector's hourly _purge
            with w:
                w.execute("DELETE FROM positions WHERE ts < ?", (D1 * 86400 + 25,))
            w.close()
            return path
        monkeypatch.setattr(rebuild_rollups, "_write_backup", backup_then_purge)
        assert main(["--db", self.path, *LOC, "--apply"]) == 0
        c = self.conn()
        assert _day_rows(c, D1) == before
        assert _sum(c, 10, D2) == rollups.day_stats(c, D2, RLAT, RLON)["coarse_sum"]
        c.close()
        assert "skip" in capsys.readouterr().out.lower()

    def test_bad_date_rejected(self):
        with pytest.raises(SystemExit):
            main(["--db", self.path, *LOC, "--since", "not-a-date"])


def _listed(out: str, day: int) -> bool:
    """True when the report has a per-day line for *day* (not the range header)."""
    return any(l.startswith(rollups_date(day) + "  coarse") for l in out.splitlines())


def rollups_date(day: int) -> str:
    import datetime as dt
    return dt.datetime.fromtimestamp(day * 86400, dt.timezone.utc).strftime("%Y-%m-%d")


def _day_rows(conn, day):
    return (sorted(tuple(r) for r in conn.execute(
                "SELECT * FROM grid_daily WHERE day=?", (day,))),
            sorted(tuple(r) for r in conn.execute(
                "SELECT * FROM coverage_daily WHERE day=?", (day,))))


@pytest.mark.parametrize("extra", [[], ["--apply"]])
def test_main_rejects_missing_db(tmp_path, monkeypatch, extra):
    """A mistyped --db must exit 1 and not create a stray DB (A2612-14).
    Dry run used to raise sqlite3.OperationalError instead."""
    monkeypatch.delenv("RSBS_LAT", raising=False)
    monkeypatch.delenv("RSBS_LON", raising=False)
    missing = tmp_path / "nope.db"
    with pytest.raises(SystemExit) as exc:
        main(["--db", str(missing), "--lat", "52.0", "--lon", "21.0", *extra])
    assert exc.value.code == 1
    assert not missing.exists()
    assert not (tmp_path / "nope.db-wal").exists()
