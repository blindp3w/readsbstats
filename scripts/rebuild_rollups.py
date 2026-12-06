#!/usr/bin/env python3
"""
rebuild_rollups.py — repair inflated daily heatmap/coverage rollups.

Before the collector fix (audit A2611-10) the live rollup accumulator counted
the fixes of single-fix "stub" flights that ``_close_flight`` later deleted
together with their positions, so ``grid_daily`` carries a few extra fixes per
day (and occasionally a coverage peak) that no committed position backs. This
script recomputes each affected UTC day from ``positions`` via
``rollups.rebuild_day(..., replace=True)``.

What is rebuilt (all safety bounds are derived from the DB, never from env
config — a hand run does not load /etc/readsbstats/readsbstats.env):
  * only days AFTER the backfill watermark (``meta.rollups_backfill_done_through``)
    and AFTER the first day that has positions (that day may be partial after a
    retention purge). Days up to the watermark are skipped by default because
    the backfill built them from positions, so they are clean. Position
    deletions made later (``purge_ghosts.py --apply``, other repairs) leave
    them stale: ``--include-backfilled`` drops the watermark bound so those
    days are compared and rebuilt too (the first-positions-day bound stays);
  * only days up to ``today_utc - 2`` (the live accumulator owns today and
    yesterday; holds are released just after midnight);
  * only days that still have positions (a day whose raw positions were purged
    keeps its rollup rows — they are the only record left);
  * fine (0.01°) rows only for days >= the oldest day that still has fine rows,
    so rows pruned by ``prune_fine`` are never resurrected.
Only days whose rollups actually differ from positions are rewritten, so a
second run reports nothing.

The receiver location is REQUIRED (coverage bearings/distances depend on it):
pass --lat/--lon, or set both RSBS_LAT and RSBS_LON in the environment.

Default is a DRY RUN on a read-only connection: per differing day it prints the
signed coarse/fine delta (rollup minus positions; + means inflation), the number
of coverage bins whose stored max_nm exceeds the positions-derived value by more
than 0.05 nm (the live path used float coords, the SQL path ×1e5-quantised
coords), and the largest such drop. ``--apply`` first writes every row it is
about to replace to ``rollups-backup-<UTC stamp>.csv.gz`` next to the DB, then
rebuilds one day per transaction (safe alongside the running collector).

Pi hand run (one-shot scripts are run by the user, as the service user):
    sudo -u readsbstats env RSBS_DATA_DIR=<data dir> \\
        /opt/readsbstats/venv/bin/python /opt/readsbstats/scripts/rebuild_rollups.py \\
        --lat <lat> --lon <lon> [--since YYYY-MM-DD] [--until YYYY-MM-DD] [--include-backfilled] [--apply]

The web map caches (heatmap:all / coverage:all) keep serving old results for up
to 6 h after --apply: restart readsbstats-web or wait.
"""

import argparse
import csv
import gzip
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from readsbstats import cleaners, config, rollups
from _purge_helpers import require_existing_db

COVERAGE_TOLERANCE_NM = 0.05
_WM_KEY = "rollups_backfill_done_through"
_BACKUP_HEADER = ["table", "scale", "day", "lat_b", "lon_b", "w",
                  "bearing_b", "max_nm"]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _resolve_location(parser: argparse.ArgumentParser, args) -> tuple[float, float]:
    """Receiver (lat, lon) from --lat/--lon, else RSBS_LAT+RSBS_LON.

    Never falls back to ``config.RECEIVER_LAT/LON`` (an example location): a
    hand run does not load the service env file."""
    lat, lon = args.lat, args.lon
    if lat is None and lon is None:
        env_lat, env_lon = os.environ.get("RSBS_LAT"), os.environ.get("RSBS_LON")
        if env_lat and env_lon:
            lat, lon = env_lat, env_lon
    if lat is None or lon is None:
        parser.error("receiver location required: pass both --lat and --lon "
                     "(or set both RSBS_LAT and RSBS_LON)")
    lat, lon = cleaners.valid_lat(lat), cleaners.valid_lon(lon)
    if lat is None or lon is None:
        parser.error("invalid receiver location: --lat must be in [-90, 90], "
                     "--lon in [-180, 180]")
    return lat, lon


def _fmt_day(day: int) -> str:
    return datetime.fromtimestamp(day * 86400, timezone.utc).strftime("%Y-%m-%d")


def _parse_date(parser: argparse.ArgumentParser, flag: str, value: str) -> int:
    try:
        dt = datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        parser.error(f"{flag}: expected a UTC date YYYY-MM-DD, got {value!r}")
    return int(dt.timestamp()) // 86400


def _open_readonly(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def _open_writable(path: str) -> sqlite3.Connection:
    from readsbstats import database  # WAL + project pragmas
    conn = database.connect(path)
    conn.row_factory = None
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def _has_positions(conn: sqlite3.Connection, day: int) -> bool:
    return conn.execute(
        "SELECT 1 FROM positions WHERE ts >= ? AND ts < ? LIMIT 1",
        (day * 86400, (day + 1) * 86400),
    ).fetchone() is not None


def _compare_day(conn, day: int, rlat: float, rlon: float,
                 fine_floor: int | None) -> dict | None:
    """Rollup-vs-positions comparison for one day, or None when it matches."""
    st = rollups.day_stats(conn, day, rlat, rlon)
    stored_coarse = conn.execute(
        "SELECT COALESCE(SUM(w), 0) FROM grid_daily WHERE scale = ? AND day = ?",
        (rollups.COARSE_SCALE, day)).fetchone()[0]
    fine = fine_floor is not None and day >= fine_floor
    fine_delta = None
    if fine:
        stored_fine = conn.execute(
            "SELECT COALESCE(SUM(w), 0) FROM grid_daily WHERE scale = ? AND day = ?",
            (rollups.FINE_SCALE, day)).fetchone()[0]
        fine_delta = stored_fine - st["fine_sum"]
    drops = []
    for bearing, stored_nm in conn.execute(
            "SELECT bearing_b, max_nm FROM coverage_daily WHERE day = ?", (day,)):
        derived = st["coverage"].get(bearing)
        drop = stored_nm if derived is None else stored_nm - derived
        if drop > COVERAGE_TOLERANCE_NM:
            drops.append(drop)
    res = {
        "day": day,
        "coarse_delta": stored_coarse - st["coarse_sum"],
        "fine": fine,
        "fine_delta": fine_delta,
        "cov_bins": len(drops),
        "max_drop": max(drops) if drops else 0.0,
    }
    if res["coarse_delta"] or res["fine_delta"] or res["cov_bins"]:
        return res
    return None


def _rebuild_checked(conn, day: int, rlat: float, rlon: float) -> bool:
    """Rebuild one day inside a write transaction that first re-checks the
    bounds and the diff: the collector keeps running, and its hourly retention
    purge can cut the oldest candidate day short (rebuilding it would replace
    the only record of the purged fixes with partial counts), and
    ``prune_fine`` can move the fine floor. Returns True when rebuilt."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        first_ts = conn.execute("SELECT MIN(ts) FROM positions").fetchone()[0]
        fine_floor = conn.execute(
            "SELECT MIN(day) FROM grid_daily WHERE scale = ?",
            (rollups.FINE_SCALE,)).fetchone()[0]
        res = None
        if first_ts is None or day <= first_ts // 86400:
            reason = "positions now start on or after this day (retention purge)"
        elif not _has_positions(conn, day):
            reason = "no positions any more"
        else:
            res = _compare_day(conn, day, rlat, rlon, fine_floor)
            reason = "no longer differs"
        if res is None:
            conn.rollback()
            print(f"skip {_fmt_day(day)}: {reason}")
            return False
        rollups.rebuild_day(conn, day, rlat, rlon, replace=True, fine=res["fine"])
        conn.commit()
        return True
    except BaseException:
        conn.rollback()
        raise


def _write_backup(conn, results: list[dict], dest_dir: Path) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    path = dest_dir / f"rollups-backup-{stamp}.csv.gz"
    with gzip.open(path, "wt", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(_BACKUP_HEADER)
        for r in results:
            scales = rollups.SCALES if r["fine"] else (rollups.COARSE_SCALE,)
            for scale in scales:
                for row in conn.execute(
                        "SELECT scale, day, lat_b, lon_b, w FROM grid_daily "
                        "WHERE day = ? AND scale = ? ORDER BY lat_b, lon_b",
                        (r["day"], scale)):
                    w.writerow(["grid_daily", row[0], row[1], row[2], row[3],
                                row[4], "", ""])
            for row in conn.execute(
                    "SELECT day, bearing_b, max_nm FROM coverage_daily "
                    "WHERE day = ? ORDER BY bearing_b", (r["day"],)):
                w.writerow(["coverage_daily", "", row[0], "", "", "",
                            row[1], row[2]])
    return path


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Rebuild inflated grid_daily/coverage_daily rows from positions "
                    "(dry run unless --apply)")
    parser.add_argument("--lat", type=float, default=None,
                        help="Receiver latitude (required unless RSBS_LAT and RSBS_LON are set)")
    parser.add_argument("--lon", type=float, default=None,
                        help="Receiver longitude (required unless RSBS_LAT and RSBS_LON are set)")
    parser.add_argument("--db", default=config.DB_PATH, help="SQLite DB path")
    parser.add_argument("--since", metavar="YYYY-MM-DD",
                        help="First UTC day to consider (clamped to the safe range)")
    parser.add_argument("--until", metavar="YYYY-MM-DD",
                        help="Last UTC day to consider (clamped to the safe range)")
    parser.add_argument("--include-backfilled", action="store_true",
                        help="Also consider days up to the backfill watermark "
                             "(use after purge_ghosts.py --apply or other position deletions)")
    parser.add_argument("--apply", action="store_true",
                        help="Rebuild differing days (default: dry run)")
    args = parser.parse_args(argv)
    require_existing_db(args.db)

    rlat, rlon = _resolve_location(parser, args)
    since = _parse_date(parser, "--since", args.since) if args.since else None
    until = _parse_date(parser, "--until", args.until) if args.until else None

    conn = _open_writable(args.db) if args.apply else _open_readonly(args.db)
    try:
        return _run(conn, args, rlat, rlon, since, until)
    finally:
        conn.close()


def _run(conn, args, rlat, rlon, since, until) -> int:
    print(f"{'APPLY' if args.apply else 'Dry run'} on {args.db}  "
          f"receiver: {rlat}, {rlon}")
    if not rollups.ready(conn):
        print("rollups are not ready (meta.rollups_ready != 1): the collector's "
              "backfill has not finished; nothing to repair.", file=sys.stderr)
        return 1
    first_ts = conn.execute("SELECT MIN(ts) FROM positions").fetchone()[0]
    if first_ts is None:
        print("No positions; nothing to do.")
        return 0
    first_pos_day = first_ts // 86400
    wm_row = conn.execute("SELECT value FROM meta WHERE key = ?", (_WM_KEY,)).fetchone()
    lower = first_pos_day + 1
    if wm_row and not args.include_backfilled:
        lower = max(lower, int(wm_row[0]) + 1)
    upper = int(time.time()) // 86400 - 2
    print(f"Safe range: {_fmt_day(lower)} .. {_fmt_day(upper)} (UTC)"
          + (" (backfilled days included)" if args.include_backfilled else ""))

    lo, hi = lower, upper
    if since is not None:
        if since < lower:
            print(f"warning: --since {_fmt_day(since)} is before the safe range; "
                  f"clamped to {_fmt_day(lower)}")
        lo = max(lower, since)
    if until is not None:
        if until > upper:
            print(f"warning: --until {_fmt_day(until)} is after the safe range; "
                  f"clamped to {_fmt_day(upper)}")
        hi = min(upper, until)
    if lo > hi:
        print("Empty day range; nothing to do.")
        return 0

    fine_floor = conn.execute(
        "SELECT MIN(day) FROM grid_daily WHERE scale = ?",
        (rollups.FINE_SCALE,)).fetchone()[0]

    results = []
    for day in range(lo, hi + 1):
        if not _has_positions(conn, day):
            continue
        res = _compare_day(conn, day, rlat, rlon, fine_floor)
        if res is None:
            continue
        results.append(res)
        fine_txt = f"  fine {res['fine_delta']:+d}" if res["fine"] else ""
        print(f"{_fmt_day(day)}  coarse {res['coarse_delta']:+d}{fine_txt}  "
              f"cov_bins {res['cov_bins']}  max_drop {res['max_drop']:.1f} nm")

    if not results:
        print("No differences; rollups already match positions.")
        return 0
    tot_c = sum(r["coarse_delta"] for r in results)
    tot_f = sum(r["fine_delta"] or 0 for r in results)
    print(f"{len(results)} day(s) differ: coarse {tot_c:+d}, fine {tot_f:+d}, "
          f"coverage bins {sum(r['cov_bins'] for r in results)}")
    if not args.apply:
        print("Dry run: nothing written. Re-run with --apply to rebuild.")
        return 0

    backup = _write_backup(conn, results, Path(args.db).resolve().parent)
    print(f"Backup of rows to be replaced: {backup}")
    rebuilt = 0
    for res in results:
        if _rebuild_checked(conn, res["day"], rlat, rlon):
            rebuilt += 1
        time.sleep(0.25)   # yield the write lock to the collector's poll loop
    print(f"Rebuilt {rebuilt} day(s).")
    print("Note: the web map caches (heatmap:all / coverage:all) keep old results "
          "for up to 6 h; restart readsbstats-web or wait.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
