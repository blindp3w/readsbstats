"""Shared helpers for the one-shot purge scripts.

Steps that two or three of them have in common live here, so that a fix reaches
all of them.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys

from readsbstats import database, posenc


# Audit-13 A13-084: commit every N flights — see purge_ghosts comment
# block for the rationale. Lives here so the three purge scripts can't
# drift; the constant is small enough that the per-script comment is
# overhead, not documentation.
BATCH_SIZE = 100


def require_existing_db(path: str) -> None:
    """Exit 1 when *path* does not exist (A2612-14).

    database.connect() silently creates a missing file, so a mistyped --db would
    leave a stray empty DB (+ -wal/-shm) and fail later with "no such table".
    Same contract as scripts/migrate_v6.py.
    """
    if not os.path.exists(path):
        print(f"error: database not found: {path}", file=sys.stderr)
        sys.exit(1)


def new_max_gs(
    conn: sqlite3.Connection,
    flight_id: int,
    bad_ids: list[int],
) -> float | None:
    """Return max gs (knots) from positions excluding the bad ones.

    v6 positions store gs as INTEGER ×10 (posenc) — decode in SQL so the
    callers keep writing plain knots to flights.max_gs (REAL).

    SQLite accepts `NOT IN ()` but the standard SQL grammar forbids it —
    use a plain WHERE when there are no exclusions (also clearer to read).
    """
    if bad_ids:
        placeholders = ",".join("?" * len(bad_ids))
        row = conn.execute(
            f"SELECT MAX(gs) / 10.0 FROM positions "
            f"WHERE flight_id = ? AND id NOT IN ({placeholders}) AND gs IS NOT NULL",
            [flight_id] + bad_ids,
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT MAX(gs) / 10.0 FROM positions "
            "WHERE flight_id = ? AND gs IS NOT NULL",
            (flight_id,),
        ).fetchone()
    # SQLite's aggregate MAX always returns exactly one row, possibly
    # `(None,)` when no rows match — `row` is never None here, so the
    # value flows through directly.
    return row[0]


def null_bad_gs(conn: sqlite3.Connection, bad: dict[int, list[int]]) -> None:
    """Null gs for bad positions and recompute max_gs for affected flights.

    NOT atomic across the whole run: see ``purge_ghosts.apply_purge``'s
    docstring for the rationale. The scripts are idempotent, so a re-run
    finishes an interrupted purge."""
    pending = 0
    for fid, bad_ids in bad.items():
        placeholders = ",".join("?" * len(bad_ids))
        conn.execute(
            f"UPDATE positions SET gs = NULL WHERE id IN ({placeholders})", bad_ids
        )
        conn.execute(
            "UPDATE flights SET max_gs = ? WHERE id = ?",
            (new_max_gs(conn, fid, bad_ids), fid),
        )
        pending += 1
        if pending >= BATCH_SIZE:
            conn.commit()
            pending = 0
    if pending:
        conn.commit()


def add_apply_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--apply", action="store_true",
                        help="Commit changes (default: dry-run)")
    parser.add_argument("--i-have-a-backup", action="store_true",
                        help="Skip the automatic VACUUM INTO snapshot taken "
                             "before --apply (you've made one yourself)")


def ready_to_apply(args: argparse.Namespace) -> bool:
    """False on a dry run. Otherwise take the snapshot, unless told not to."""
    if not args.apply:
        print("\nDry-run — pass --apply to commit changes.")
        return False
    if not args.i_have_a_backup:
        print(f"\nSnapshot: {database.snapshot_db(args.db)}")
    return True


def flight_label(flight: sqlite3.Row) -> str:
    """Callsign and registration, or the ICAO address when both are missing."""
    return " ".join(filter(None, [flight["callsign"], flight["registration"]])) or flight["icao_hex"]


def fmt(value: float | None) -> str:
    return "NULL" if value is None else f"{value:.1f}"


_ADSB_CODES = tuple(posenc.SOURCE_TO_CODE[t] for t in posenc.ADSB_SOURCE_TYPES)
_MLAT_CODE = posenc.SOURCE_TO_CODE["mlat"]


def recompute_flight_aggregates(conn: sqlite3.Connection, flight_id: int) -> None:
    """Rewrite a flight's denormalised aggregates from its surviving positions.

    Updates ``total_positions``, ``adsb_positions``, ``mlat_positions``,
    ``primary_source``, ``lat_min/max``, ``lon_min/max``, ``max_alt_baro``,
    ``max_gs``, ``min_rssi``/``max_rssi`` and ``last_seen`` (MAX(ts) of the
    survivors; unchanged when none survive). It does NOT touch
    ``max_distance_nm`` / ``max_distance_bearing`` — those need the receiver
    location, so the caller owns them. Does not commit.

    Positions are scaled integers (posenc): lat/lon are decoded in SQL (/1e5),
    gs and rssi (/10). ``primary_source`` uses ``posenc.primary_source`` —
    never import ``collector`` from a script (import-time logging config and
    SIGTERM/SIGINT handlers).
    """
    adsb_in = ",".join("?" * len(_ADSB_CODES))
    row = conn.execute(
        f"SELECT COUNT(*) AS total, "
        f"       COALESCE(SUM(source IN ({adsb_in})), 0) AS adsb, "
        f"       COALESCE(SUM(source = ?), 0) AS mlat, "
        f"       MIN(lat) / 100000.0 AS lat_min, MAX(lat) / 100000.0 AS lat_max, "
        f"       MIN(lon) / 100000.0 AS lon_min, MAX(lon) / 100000.0 AS lon_max, "
        f"       MAX(alt_baro) AS max_alt, MAX(gs) / 10.0 AS max_gs, "
        f"       MIN(rssi) / 10.0 AS min_rssi, MAX(rssi) / 10.0 AS max_rssi, "
        f"       MAX(ts) AS last_ts "
        f"FROM positions WHERE flight_id = ?",
        (*_ADSB_CODES, _MLAT_CODE, flight_id),
    ).fetchone()
    total, adsb, mlat = row[0], row[1], row[2]
    conn.execute(
        "UPDATE flights SET total_positions = ?, adsb_positions = ?, "
        "mlat_positions = ?, primary_source = ?, "
        "lat_min = ?, lat_max = ?, lon_min = ?, lon_max = ?, "
        "max_alt_baro = ?, max_gs = ?, min_rssi = ?, max_rssi = ?, "
        "last_seen = COALESCE(?, last_seen) WHERE id = ?",
        (total, adsb, mlat, posenc.primary_source(adsb, mlat, total),
         row[3], row[4], row[5], row[6], row[7], row[8], row[9], row[10],
         row[11], flight_id),
    )
