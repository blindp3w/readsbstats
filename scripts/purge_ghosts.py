#!/usr/bin/env python3
"""
purge_ghosts.py — one-shot cleanup of ghost positions from the positions table.

Ghost positions are ADS-B outliers where the implied speed from the preceding
good position in the same flight exceeds MAX_SPEED_KTS.  The same logic as the
collector's real-time filter: a rejected position does NOT advance the reference
point, so a single ghost does not cascade and mark the next real position bad.

After removing ghosts, the flight's denormalised aggregates are recomputed from
the surviving positions: max_distance_nm / max_distance_bearing (from the
receiver location), total/adsb/mlat position counts, primary_source, the
lat/lon bounding box, max_alt_baro, max_gs, min/max rssi and last_seen.

Not rewritten: the permanent ``coverage_daily`` / ``grid_daily`` rollups keep
whatever the ghosts contributed (fix them afterwards with
``rebuild_rollups.py --include-backfilled``), and
flights still open (rows in ``active_flights``) are skipped — the collector owns
them; re-run after they close.

The receiver location is REQUIRED: pass --lat/--lon, or set both RSBS_LAT and
RSBS_LON in the environment. A hand run does not load
/etc/readsbstats/readsbstats.env, and silently using the code default (an
example location) would corrupt max_distance_nm for every purged flight.

Usage:
    python purge_ghosts.py --lat LAT --lon LON [--db PATH] [--max-speed N] [--apply]

Dry-run (default) — prints a report without touching the DB.
Pass --apply to commit the changes.
"""

import argparse
import itertools
import logging
import os
import sqlite3

from readsbstats import cleaners, config, database, geo
# _BATCH_SIZE (A13-084): single source of truth for the batch-commit cadence
# shared by the three purge scripts.
from _purge_helpers import BATCH_SIZE as _BATCH_SIZE, recompute_flight_aggregates, require_existing_db

log = logging.getLogger("purge_ghosts")

# ---------------------------------------------------------------------------
# Geometry
# ---------------------------------------------------------------------------

haversine_nm = geo.haversine_nm


# ---------------------------------------------------------------------------
# Core logic
# ---------------------------------------------------------------------------

def _velocity_pass(
    positions: list,
    max_speed_kts: int,
    reverse: bool = False,
) -> tuple[list[int], int]:
    """
    Single-direction velocity pass over a position list.

    Returns (ghost_ids, survivor_count).  When reverse=True the list is
    iterated right-to-left (catches opening ghosts from the far end).
    Rejected positions are NOT used as the reference for the next comparison.
    """
    seq = reversed(positions) if reverse else iter(positions)
    prev = None
    ghost_ids: list[int] = []
    survivors = 0

    for pos in seq:
        # Skip rows without coordinates — haversine_nm would crash on None.
        if pos["lat"] is None or pos["lon"] is None:
            continue
        if prev is not None:
            dt = abs(pos["ts"] - prev["ts"])
            if dt > 0:
                dist = haversine_nm(prev["lat"], prev["lon"], pos["lat"], pos["lon"])
                implied_kts = dist / (dt / 3600.0)
                if implied_kts > max_speed_kts:
                    ghost_ids.append(pos["id"])
                    continue
        prev = pos
        survivors += 1

    return ghost_ids, survivors


def find_ghost_ids(
    conn: sqlite3.Connection,
    max_speed_kts: int,
) -> dict[int, list[int]]:
    """
    Scan every flight and return {flight_id: [ghost_position_ids]}.

    Uses a forward velocity pass.  If only one position survives (meaning the
    very first position was a bad anchor that poisoned all comparisons), falls
    back to a backward pass which correctly identifies the opening ghost.

    improvements.md #126: streams one ordered query through ``itertools.groupby``
    instead of issuing ``SELECT DISTINCT flight_id`` followed by one
    per-flight SELECT.  On a 35 k-flight DB that's ~35 k round trips
    eliminated.
    """
    # v6 positions: lat/lon are scaled INTEGERs (×1e5) — decode in SQL.
    cursor = conn.execute(
        "SELECT flight_id, id, ts, lat / 100000.0 AS lat, lon / 100000.0 AS lon "
        "FROM positions "
        "WHERE lat IS NOT NULL AND lon IS NOT NULL "
        "ORDER BY flight_id, ts"
    )

    ghosts: dict[int, list[int]] = {}

    for fid, group in itertools.groupby(cursor, key=lambda r: r["flight_id"]):
        positions = list(group)

        ghost_ids, survivors = _velocity_pass(positions, max_speed_kts, reverse=False)

        # `positions` is already coordinate-filtered by the SELECT above, so
        # len(positions) is the count of comparable fixes.
        if survivors * 2 < len(positions):
            # More than half the positions were flagged — the first position was
            # likely a ghost anchor that poisoned all comparisons. The backward
            # pass starts from the real track end and correctly identifies it.
            bwd_ids, bwd_survivors = _velocity_pass(positions, max_speed_kts, reverse=True)
            if bwd_survivors * 2 < len(positions):
                # The backward pass is ALSO poisoned: the flight is bookended by
                # outliers at BOTH ends, so neither anchor is trustworthy. Trusting
                # the poisoned backward result here would delete the real fixes and
                # keep the trailing ghost. Skip the flight (flag nothing) and warn
                # for manual review rather than mis-purge real data. (Audit 2026-06-20)
                log.warning(
                    "flight %s bookended by outliers (both velocity passes "
                    "poisoned); skipping — review manually",
                    fid,
                )
                continue
            ghost_ids = bwd_ids

        if ghost_ids:
            ghosts[fid] = ghost_ids

    return ghosts


def _farthest_after_purge(
    conn: sqlite3.Connection,
    flight_id: int,
    ghost_ids: list[int],
    rlat: float,
    rlon: float,
) -> tuple[float, float] | None:
    """Return ``(max_distance_nm, bearing_deg)`` of the farthest SURVIVING
    position of a flight, or ``None`` when no surviving position has coordinates.

    The bearing is the receiver→point initial bearing of the position that set
    the max distance — keeping the two ``flights`` columns in lockstep exactly as
    the collector does (``collector._open_flight`` / the per-sample flight update on insert and the
    crossing recompute in ``collector._purge``). The ``lat/lon IS NOT NULL`` filter also avoids
    a ``haversine_nm(None, …)`` crash on a coordinate-less position row.
    """
    # SQLite accepts `NOT IN ()` but the standard SQL grammar forbids it —
    # use a plain WHERE when there are no exclusions (also clearer to read).
    if ghost_ids:
        placeholders = ",".join("?" * len(ghost_ids))
        rows = conn.execute(
            f"SELECT lat / 100000.0 AS lat, lon / 100000.0 AS lon "
            f"FROM positions "
            f"WHERE flight_id = ? AND id NOT IN ({placeholders}) "
            f"AND lat IS NOT NULL AND lon IS NOT NULL",
            [flight_id] + ghost_ids,
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT lat / 100000.0 AS lat, lon / 100000.0 AS lon "
            "FROM positions "
            "WHERE flight_id = ? AND lat IS NOT NULL AND lon IS NOT NULL",
            (flight_id,),
        ).fetchall()
    if not rows:
        return None
    dist, far = max(
        ((haversine_nm(rlat, rlon, r["lat"], r["lon"]), r) for r in rows),
        key=lambda t: t[0],
    )
    return dist, geo.bearing(rlat, rlon, far["lat"], far["lon"])


def max_distance_after_purge(
    conn: sqlite3.Connection,
    flight_id: int,
    ghost_ids: list[int],
    rlat: float,
    rlon: float,
) -> float | None:
    """Compute the new max_distance_nm excluding the ghost positions.

    Thin wrapper over :func:`_farthest_after_purge` (the single source of truth
    for the surviving-position scan); kept for the dry-run report and callers
    that only need the distance.
    """
    pair = _farthest_after_purge(conn, flight_id, ghost_ids, rlat, rlon)
    return pair[0] if pair is not None else None


# Commit every N flights so a multi-thousand-flight purge doesn't hold the
# SQLite write lock for the whole run (would starve the collector). The
# delete/update for a single flight stays in one transaction; only the
# batch boundary commits early. (_BATCH_SIZE imported at top — A13-084.)


def active_flight_ids(conn: sqlite3.Connection) -> set[int]:
    """Flight ids the collector currently holds open (``active_flights``)."""
    return {r[0] for r in conn.execute("SELECT flight_id FROM active_flights")}


def apply_purge(
    conn: sqlite3.Connection,
    ghosts: dict[int, list[int]],
    rlat: float,
    rlon: float,
) -> list[int]:
    """Delete ghost positions and recompute the flight aggregates.

    Per flight: ``DELETE positions``, then max_distance_nm / bearing from the
    survivors, then :func:`recompute_flight_aggregates` (counts, bbox, max_gs,
    rssi, primary_source, last_seen). Flights in ``active_flights`` are skipped
    (the collector owns them and rewrites their aggregates itself); their ids
    are returned so the caller can report them.

    NOT atomic across the whole run. Audit-12 Phase 3 switched from one
    transaction wrapping the entire flight loop to per-``_BATCH_SIZE``
    commits — the original blanket transaction held the SQLite write
    lock long enough to starve the collector on multi-thousand-flight
    purges. The trade-off: a Ctrl-C / OSError / disk-full mid-run leaves
    the DB partially purged (some flights have updated
    aggregates, others still reference deleted position IDs).

    Each *individual* flight's ``DELETE positions`` + ``UPDATE flights``
    pair is still atomic (one transaction up to the batch boundary).
    The script is idempotent: re-running it after an interrupted run
    finishes the work cleanly because the find-phase rescans every flight.
    """
    pending = 0
    active = active_flight_ids(conn) if ghosts else set()
    skipped: list[int] = []
    for fid, ghost_ids in ghosts.items():
        if fid in active:
            skipped.append(fid)
            continue
        placeholders = ",".join("?" * len(ghost_ids))
        conn.execute(
            f"DELETE FROM positions WHERE id IN ({placeholders})", ghost_ids
        )
        # Ghosts are already deleted, so pass ghost_ids=[]. Recompute distance
        # AND bearing together so the polar/range plot never points at a deleted
        # position (audit 2026-06-15); mirrors the collector's paired update.
        pair = _farthest_after_purge(conn, fid, [], rlat, rlon)
        new_max, new_bearing = pair if pair is not None else (None, None)
        conn.execute(
            "UPDATE flights SET max_distance_nm = ?, max_distance_bearing = ? "
            "WHERE id = ?",
            (new_max, new_bearing, fid),
        )
        recompute_flight_aggregates(conn, fid)
        pending += 1
        if pending >= _BATCH_SIZE:
            conn.commit()
            pending = 0
    if pending:
        conn.commit()
    return skipped


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _resolve_location(parser: argparse.ArgumentParser, args) -> tuple[float, float]:
    """Receiver (lat, lon) from --lat/--lon, else RSBS_LAT+RSBS_LON.

    Never falls back to ``config.RECEIVER_LAT/LON``: a hand-run script does not
    load the service env file, so the code default (an example location) would
    silently skew every recomputed max_distance_nm.
    """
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


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Remove ghost ADS-B positions and recompute flight aggregates"
    )
    parser.add_argument("--lat", type=float, default=None,
                        help="Receiver latitude (required unless RSBS_LAT and RSBS_LON are set)")
    parser.add_argument("--lon", type=float, default=None,
                        help="Receiver longitude (required unless RSBS_LAT and RSBS_LON are set)")
    parser.add_argument("--db",        default=config.DB_PATH,        help="SQLite DB path")
    parser.add_argument("--max-speed", default=config.MAX_SPEED_KTS,  type=int,
                        help=f"Speed threshold in kts (default: {config.MAX_SPEED_KTS})")
    parser.add_argument("--apply",     action="store_true",
                        help="Commit changes (default: dry-run)")
    parser.add_argument("--i-have-a-backup", action="store_true",
                        help="Skip the automatic VACUUM INTO snapshot taken "
                             "before --apply (you've made one yourself)")
    args = parser.parse_args()
    require_existing_db(args.db)

    rlat, rlon = _resolve_location(parser, args)

    # Audit-13 A13-056: use the shared connection helper so the script
    # inherits WAL mode + busy_timeout=30s — raw sqlite3.connect leaves
    # busy_timeout at 0 and fails immediately under collector contention.
    conn = database.connect(args.db)

    print(f"Scanning {args.db}  threshold: {args.max_speed} kts  "
          f"receiver: {rlat}, {rlon}  "
          f"({'APPLY' if args.apply else 'dry-run'})")

    ghosts = find_ghost_ids(conn, args.max_speed)
    total = sum(len(v) for v in ghosts.values())

    if total == 0:
        print("No ghost positions found.")
        conn.close()
        return

    print(f"\n{total} ghost position(s) across {len(ghosts)} flight(s):\n")
    active = active_flight_ids(conn)

    for fid, ghost_ids in sorted(ghosts.items()):
        flight = conn.execute(
            "SELECT icao_hex, callsign, max_distance_nm FROM flights WHERE id = ?",
            (fid,),
        ).fetchone()
        label = f"{flight['icao_hex']} {flight['callsign'] or ''}".strip() if flight else f"flight {fid}"
        old_max = flight["max_distance_nm"] if flight else None
        new_max = max_distance_after_purge(conn, fid, ghost_ids, rlat, rlon)
        old_str = f"{old_max:.1f}" if old_max is not None else "NULL"
        new_str = f"{new_max:.1f}" if new_max is not None else "NULL"
        note = "  [ACTIVE - skipped on --apply]" if fid in active else ""
        print(f"  [{fid}] {label:20s}  {len(ghost_ids)} ghost(s)  "
              f"max_dist {old_str} → {new_str} nm{note}")

    n_active = sum(1 for fid in ghosts if fid in active)
    if n_active:
        print(f"\n{n_active} flight(s) are still open (active) and are left untouched "
              f"on --apply; re-run once they close.")

    if not args.apply:
        print("\nDry-run — pass --apply to commit changes.")
        conn.close()
        return

    if not args.i_have_a_backup:
        snapshot = database.snapshot_db(args.db)
        print(f"\nSnapshot: {snapshot}")

    skipped = apply_purge(conn, ghosts, rlat, rlon)
    done = {fid: ids for fid, ids in ghosts.items() if fid not in set(skipped)}
    print(f"\nDone — removed {sum(len(v) for v in done.values())} ghost position(s), "
          f"updated {len(done)} flight(s)"
          + (f", skipped {len(skipped)} active flight(s)." if skipped else "."))
    conn.close()


if __name__ == "__main__":
    main()
