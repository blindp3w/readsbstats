"""
readsbstats — collector daemon.

Polls /run/readsb/aircraft.json every POLL_INTERVAL_SEC seconds, detects
flight events (gaps > FLIGHT_GAP_SEC = new flight), and writes positions +
flight aggregates to SQLite.

Run as a systemd service (see systemd/readsbstats-collector.service).
"""

import datetime
import heapq
import itertools
import json
import logging
import math
import os
import pathlib
import queue
import re
import shutil
import signal
import socket
import sqlite3
import statistics
import sys
import threading
import time
from typing import NamedTuple

from . import adsbx_enricher, cleaners, config, database, enrichment, geo, icao_ranges, metrics_collector, notifier, posenc, rollups, route_enricher, startup_check
from .cleaners import clean_short_text
from .outage_log import OutageLog

# 24-bit Mode-S address, lowercase hex. Validated *after* stripping the
# leading ~ that marks MLAT entries. 000000 / ffffff are ADS-B sentinels
# for "no transponder address" and are rejected at the call site.
_ICAO_RE = re.compile(r"[0-9a-f]{6}")


def _coerce_float(v) -> float | None:
    """Return ``v`` as a finite float, or None for anything that would
    raise inside a comparison or arithmetic (strings, bools, NaN/Inf).

    bool is excluded explicitly because ``isinstance(True, int)`` is
    True in Python and we want to reject feed data like ``"gs": true``."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        f = float(v)
        return f if math.isfinite(f) else None
    return None


def _coerce_int(v) -> int | None:
    """Like ``_coerce_float`` but for integer-typed columns. Floats are
    truncated; non-finite values return None."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return int(v) if math.isfinite(v) else None
    return None


def _cap(value, maxlen: int):
    """BE-8 (Audit 2026-05-31): bound a feed-supplied string to ``maxlen``
    characters. A corrupt or abusive feed could otherwise persist an
    arbitrarily long callsign/registration/etc. into the ``flights`` row.
    Non-strings and empties collapse to None."""
    if not isinstance(value, str):
        return None
    return value[:maxlen] or None

# Sentinel written at startup, removed only on clean shutdown.
# Presence on next startup → previous run ended uncleanly → run quick_check.
_SENTINEL: pathlib.Path = pathlib.Path(config.DB_PATH).parent / ".dirty_shutdown"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
    stream=sys.stdout,
)
# httpx logs every request at INFO — half of the journal; keep warnings only.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("collector")

# ---------------------------------------------------------------------------
# In-memory state (rebuilt from active_flights table on startup)
# ---------------------------------------------------------------------------
# { icao_hex: {"flight_id": int, "last_seen": int, "last_pos_ts": int,
#              "last_lat": float|None, "last_lon": float|None,
#              "last_gs": float|None, "last_gs_ts": int,
#              "rollup_hold": tuple[tuple, ...] | None,
#              "wl_alerted": bool} }
# `rollup_hold` is an immutable tuple of held (ts, lat, lon, dist_nm, bearing)
# samples, None once released (see `_open_flight`).
_active: dict[str, dict] = {}

# ICAOs already notified for mil/interesting (first-sighting); pre-loaded from DB on startup.
# Intentionally unbounded (audit-12 #186): a bounded LRU would re-alert for the
# oldest ICAOs after wraparound, which is the wrong behaviour for "first-ever
# sighting" semantics. The set is bounded in practice by the number of distinct
# flagged/anonymous ICAOs we've ever seen (~tens of thousands over years; <50MB
# of resident memory). Pre-load happens via `_load_notified()` on startup.
_notified_icao: set[str] = set()
# flight_ids already notified for an emergency squawk. Bounded by
# max-concurrent-active-flights: `_close_flight` calls `discard(flight_id)`
# when the flight finalises (audit-12 #186).
_squawk_notified: set[int] = set()
# date on which the last daily summary was sent
_last_summary_date: datetime.date | None = None

_running = True

# Single long-lived dispatch thread + queue.  Photo download + Telegram upload
# can take ~20 s per alert in the worst case; doing this inline in `_poll()`
# would block the poll loop, and spawning a thread per poll would let threads
# accumulate.  The consumer reads alerts serially.
# Bounded so a slow Telegram / photo-CDN during a burst can't grow the queue
# without limit (the consumer does a DB lookup + up to a ~10 MB photo download
# per item — an unbounded backlog is a slow memory leak). 500 is generous:
# normal bursts never approach it. On overflow the hot-path producer
# (`_enqueue_alert`, called from `_poll`) sheds load rather than blocking — a
# blocking put in `_poll` would stall the systemd watchdog (PERF-3).
_NOTIFICATION_QUEUE_MAXSIZE = 500
_notification_queue: "queue.Queue[tuple | None]" = queue.Queue(
    maxsize=_NOTIFICATION_QUEUE_MAXSIZE
)
_consumer_thread: threading.Thread | None = None
# Back-compat alias for tests that want to assert the dispatch thread is
# daemon / non-main.
_notifications_thread: threading.Thread | None = None


# True while sd_notify sends fail, so a persistent failure warns once, not on
# every 20 s heartbeat.
_notify_failing = False


def _sd_notify(msg: str) -> None:
    """Send a notification to systemd (no-op if not running under systemd).

    Never raises (A2612-06): an OSError here used to kill the watchdog thread,
    after which systemd killed a healthy collector at WatchdogSec, and to crash
    startup at READY=1. A failed send is logged and the next one retried."""
    global _notify_failing
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr[0] == "@":
        addr = "\0" + addr[1:]
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            sock.sendto(msg.encode(), addr)
        finally:
            sock.close()
    except OSError as exc:
        if not _notify_failing:
            log.warning("sd_notify(%s) failed: %s — will keep retrying",
                        msg.split("=", 1)[0], exc)
        _notify_failing = True
        return
    if _notify_failing:
        log.info("sd_notify recovered")
        _notify_failing = False


# Heartbeat interval: WatchdogSec is 60s in the unit file; ticking every 20s
# leaves a 3× margin so a single skipped beat (or a long DB lock) won't trip
# the watchdog.  The thread runs independently of `_poll()` so a write blocked
# on a CREATE INDEX (background migration) cannot starve the heartbeat.
_WATCHDOG_INTERVAL_SEC = 20

# Positions purged per transaction. 50k rows ≈ a few MB of WAL — large
# enough to finish in minutes, small enough that the writer lock yields
# to the poll loop between batches (first enablement against months of
# backlog would otherwise be one giant transaction of random HDD I/O).
_PURGE_BATCH = 50_000


def _watchdog_loop() -> None:
    while _running:
        _sd_notify("WATCHDOG=1")
        # Sleep in short slices so shutdown is responsive.
        for _ in range(_WATCHDOG_INTERVAL_SEC):
            if not _running:
                return
            time.sleep(1)


def _shutdown(sig, frame):
    global _running
    log.info("Received signal %s, shutting down…", sig)
    _running = False


signal.signal(signal.SIGTERM, _shutdown)
signal.signal(signal.SIGINT, _shutdown)


# ---------------------------------------------------------------------------
# Distance helpers
# ---------------------------------------------------------------------------

haversine_nm = geo.haversine_nm


# ---------------------------------------------------------------------------
# Source classification helpers
# ---------------------------------------------------------------------------

def _is_adsb(source_type: str | None) -> bool:
    return posenc.is_adsb_source(source_type)


def _is_mlat(source_type: str | None) -> bool:
    return source_type == "mlat"


def _primary_source(adsb: int, mlat: int, total: int) -> str:
    return posenc.primary_source(adsb, mlat, total)


# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------

def _rebuild_rollup_hold(
    conn: sqlite3.Connection, flight_id: int, total_positions: int | None,
) -> tuple | None:
    """Rollup hold of a restored flight: its stored fixes as rollup samples
    while it is below MIN_POSITIONS_KEEP, else ``None`` (already released)."""
    if total_positions is None or total_positions >= config.MIN_POSITIONS_KEEP:
        return None
    hold = []
    for r in conn.execute(
        "SELECT ts, lat / 100000.0 AS lat, lon / 100000.0 AS lon "
        "FROM positions WHERE flight_id = ? AND lat IS NOT NULL "
        "AND lon IS NOT NULL ORDER BY ts",
        (flight_id,),
    ):
        lat, lon = r["lat"], r["lon"]
        hold.append((
            r["ts"], lat, lon,
            haversine_nm(config.RECEIVER_LAT, config.RECEIVER_LON, lat, lon),
            geo.bearing(config.RECEIVER_LAT, config.RECEIVER_LON, lat, lon),
        ))
    return tuple(hold)


def _load_active(conn: sqlite3.Connection) -> None:
    """Reload the in-memory active-flights dict from the DB table.

    Audit-13 A13-002: previous query window-functioned the entire
    `positions` table on every startup — seconds-long stall on a
    multi-million-row table. The replacement uses a per-flight
    correlated subquery with a reverse scan of `idx_positions_flight_ts`
    (which is on `(flight_id, ts)`), so each lookup is O(log n)
    instead of O(n). Ties on ts within a flight are handled in two
    stages: the poll loop rejects strictly-backward pos_ts up front, and
    the ghost filter's `dt <= 0` drops equal-ts re-reports once a prior
    fix exists; if a tie ever reached the table, the reverse index scan
    returns the highest-rowid row — the same row the old ORDER BY id DESC
    picked.

    A2611-10: flights still below ``MIN_POSITIONS_KEEP`` positions get their
    ``rollup_hold`` rebuilt from the stored positions (at most MIN-1 rows via
    ``idx_positions_flight_ts``), so a restart neither loses nor double-counts
    their fixes. Accepted edge: raising ``RSBS_MIN_POSITIONS`` across a
    restart can re-hold fixes the old run already released to the rollups
    (at most MIN-1 extra counts per open flight); lowering it is the mirror
    case (up to old-MIN-1 held fixes per open flight never counted).
    ``scripts/rebuild_rollups.py`` repairs either later.

    A2611-11: a clean stop leaves the open flights in ``active_flights`` (no
    shutdown finalisation), so this restores them to continue after the
    restart. ``active_flights.last_seen`` is the flight's OPEN time and is never
    updated, so the restored ``last_seen`` comes from ``flights.last_seen``
    (the latest fix); with the open time a flight open longer than
    ``FLIGHT_GAP_SEC`` would be split on the first poll. The emergency-squawk
    dedupe (``_squawk_notified``) is rebuilt from ``flights.squawk`` (the latest
    known squawk). This is a full reload: ``_active`` and ``_squawk_notified``
    are both cleared first; the only caller is ``main()`` at startup, before
    the first poll, so nothing else owns entries in them. A flight that stayed
    down longer than the gap is closed by the first poll's expiry loop, and a
    restored flight stamped ahead of the wall clock (clock stepped back across
    the restart) is closed by the first poll too (`_CLOCK_STEP_BACK_TOL_SEC`).
    """
    _active.clear()
    _squawk_notified.clear()
    rows = conn.execute(
        """
        SELECT af.icao_hex, af.flight_id,
               COALESCE(f.last_seen, af.last_seen) AS last_seen,
               f.squawk AS squawk, f.callsign AS callsign,
               f.registration AS registration,
               p.lat / 100000.0 AS lat, p.lon / 100000.0 AS lon,
               p.ts AS pos_ts, p.gs / 10.0 AS gs,
               f.total_positions AS total_positions
        FROM active_flights af
        LEFT JOIN flights f ON f.id = af.flight_id
        LEFT JOIN positions p ON p.id = (
            SELECT id FROM positions
            WHERE flight_id = af.flight_id
            ORDER BY ts DESC
            LIMIT 1
        )
        """
    ).fetchall()
    watchlist = _load_watchlist(conn)
    for row in rows:
        # Audit 17: test `pos_ts is not None`, not truthiness — a LEFT JOIN with
        # no positions row yields NULL (→ None), but a real epoch `0` is a
        # legitimate (if pathological) timestamp and must not be conflated with
        # "no position" or it would drop the restored ghost/GS-filter baseline.
        has_pos = row["pos_ts"] is not None
        _active[row["icao_hex"]] = {
            "flight_id": row["flight_id"],
            "last_seen": row["last_seen"],
            "last_pos_ts": row["pos_ts"] if has_pos else row["last_seen"],
            "last_lat": row["lat"] if has_pos else None,
            "last_lon": row["lon"] if has_pos else None,
            "last_gs": row["gs"] if has_pos else None,
            "last_gs_ts": row["pos_ts"] if has_pos else row["last_seen"],
            "rollup_hold": _rebuild_rollup_hold(conn, row["flight_id"],
                                                row["total_positions"]),
            # A match on the stored identity was alerted before the restart.
            # Without one the flight can still alert, e.g. once its callsign
            # is known.
            "wl_alerted": _watchlist_hit(
                watchlist, icao=row["icao_hex"], registration=row["registration"],
                callsign=row["callsign"]) is not None,
        }
        if row["squawk"] in notifier.EMERGENCY_SQUAWKS:
            _squawk_notified.add(row["flight_id"])
    log.info("Loaded %d active flights from DB", len(_active))


def _enrich(conn: sqlite3.Connection, icao: str, registration, aircraft_type):
    """
    Look up aircraft_db and adsbx_overrides for reg/type/flags.
    Always queries (cached) so that flags are available even when readsb
    already supplied reg+type.
    Returns (registration, aircraft_type, type_desc, flags, found_in_db).
    """
    db_row = enrichment.lookup_aircraft(conn, icao)
    flags        = 0
    found_in_db  = db_row is not None
    if db_row:
        registration  = registration  or db_row.get("registration")
        aircraft_type = aircraft_type or db_row.get("type_code")
        flags         = db_row.get("flags") or 0

    # Merge ADSBexchange overrides (OR-merge flags, fill missing fields)
    adsbx_row = enrichment.lookup_adsbx(conn, icao)
    if adsbx_row:
        flags         = flags | (adsbx_row.get("flags") or 0)
        registration  = registration  or adsbx_row.get("registration")
        aircraft_type = aircraft_type or adsbx_row.get("type_code")
        found_in_db   = True

    # A2611-R15: a description is shown only if it belongs to the type actually
    # chosen (feed -> aircraft_db -> adsbx).  Same pairing as the SQL
    # api/_deps._ENRICH_DESC (``IS`` semantics: None matches None).  A mismatch
    # leaves None so the alert falls back to the type code.
    type_desc = None
    if db_row and db_row.get("type_code") == aircraft_type:
        type_desc = db_row.get("type_desc")
    if type_desc is None and adsbx_row and adsbx_row.get("type_code") == aircraft_type:
        type_desc = adsbx_row.get("type_desc")

    # Computed anonymous bit: address falls outside any state-allocated block.
    # Mirrors the SQL CASE in api._deps._FLAGS_EXPR_F so retention and notification
    # logic in this module see the same bitmask the UI / API surface.
    if icao_ranges.is_anonymous_icao(icao):
        flags |= config.FLAG_ANONYMOUS

    return registration, aircraft_type, type_desc, flags, found_in_db


def _open_flight(
    conn: sqlite3.Connection,
    icao: str,
    pos_ts: int,
    callsign,
    registration,
    aircraft_type,
    squawk,
    category,
    lat: float,
    lon: float,
    alt: int | None,
    gs,
    source_type,
    distance_nm: float | None,
    distance_bearing: float | None,
) -> int:
    """Insert a new flight row and register it as active. Returns flight_id."""
    # `source_type` is accepted for call-site symmetry but unused here — the
    # opening flights row stores no per-fix source; the first _insert_position
    # records it. Kept rather than churn ~16 callers. (Audit 2026-06-20)
    cur = conn.execute(
        """
        INSERT INTO flights
            (icao_hex, callsign, registration, aircraft_type, squawk, category,
             first_seen, last_seen,
             max_alt_baro, max_gs, max_distance_nm, max_distance_bearing,
             total_positions, adsb_positions, mlat_positions,
             lat_min, lat_max, lon_min, lon_max)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,0,0,0,?,?,?,?)
        """,
        (
            icao, callsign, registration, aircraft_type, squawk, category,
            pos_ts, pos_ts,
            alt, gs, distance_nm, distance_bearing,
            lat, lat, lon, lon,
        ),
    )
    flight_id = cur.lastrowid
    conn.execute(
        "INSERT OR REPLACE INTO active_flights VALUES (?,?,?)",
        (icao, flight_id, pos_ts),
    )
    _active[icao] = {
        "flight_id": flight_id,
        "last_seen": pos_ts,
        # Invariant: paired with the strict `<` skip in _ingest_aircraft —
        # only strictly-backward `pos_ts < last_pos_ts` is skipped up front,
        # so the collector tolerates NTP backward-steps. An equal timestamp
        # passes that check but is then dropped by the ghost filter's
        # `dt <= 0` once a prior fix (last_lat/last_lon) exists.
        "last_pos_ts": pos_ts,
        "last_lat": lat,
        "last_lon": lon,
        "last_gs": gs,
        "last_gs_ts": pos_ts,
        # A2611-10: rollup samples held back until the flight is sure to
        # survive _close_flight (see _ingest_aircraft). An immutable tuple —
        # rebuilt, never mutated — so the one-level `dict(v)` snapshots of
        # `_active` stay valid restore points; None once released.
        "rollup_hold": (),
        "wl_alerted": False,    # one watchlist alert per flight
    }
    return flight_id


def _close_flight(conn: sqlite3.Connection, icao: str) -> tuple:
    """Finalise a flight: compute primary_source, delete if too few positions.

    Returns the rollup samples still held back for this flight (A2611-10):
    ``()`` when the flight was deleted as an unflagged stub, or there was
    nothing to close; otherwise the remaining ``rollup_hold`` (empty once
    released), which the caller adds to the accumulator after the savepoint
    is released. Flagged stubs are kept, so their held fixes count.

    Precondition (Audit 2026-06-01 W): the caller must ensure these writes
    commit or roll back atomically. The function issues 3-5 dependent writes
    (DELETE active_flights, optional DELETE flights, UPDATE positions.gs=NULL,
    UPDATE flights.max_gs, UPDATE flights.primary_source) and does NOT open
    its own transaction. All current callers satisfy this:

      * ``_ingest_aircraft`` (gap closure) and ``_close_isolated`` (expiry):
        inside a per-aircraft SAVEPOINT nested in ``_poll``'s explicit
        transaction; on error the savepoint and the popped ``_active`` /
        ``_squawk_notified`` state are rolled back together.

    Do NOT call this from a connection in autocommit mode
    (``isolation_level=None``); partial state on failure will not roll back.
    """
    state = _active.pop(icao, None)
    if state is None:
        return ()
    flight_id = state["flight_id"]
    conn.execute("DELETE FROM active_flights WHERE icao_hex = ?", (icao,))
    # Audit-12 #186 — keep _squawk_notified bounded by max-active-flights.
    _squawk_notified.discard(flight_id)

    row = conn.execute(
        "SELECT total_positions, adsb_positions, mlat_positions FROM flights WHERE id = ?",
        (flight_id,),
    ).fetchone()

    if row is None:
        return ()

    total = row["total_positions"]
    if total < config.MIN_POSITIONS_KEEP:
        # Keep flagged aircraft (military/interesting/anonymous) even with few
        # positions — single-position sightings at the edge of range are still
        # valuable, and a non-ICAO hex is the whole point of FLAG_ANONYMOUS.
        _, _, _, flags, _ = _enrich(conn, icao, None, None)
        if not (flags & (config.FLAG_MILITARY | config.FLAG_INTERESTING | config.FLAG_ANONYMOUS)):
            conn.execute("DELETE FROM flights WHERE id = ?", (flight_id,))
            return ()

    # Statistical outlier filter: null MLAT GS values that are extreme outliers
    # vs. the flight's own distribution.  Catches isolated leading spikes that
    # the per-sample acceleration filter misses (no predecessor, or huge time gap).
    mlat_gs = conn.execute(
        "SELECT id, gs / 10.0 AS gs FROM positions "
        "WHERE flight_id = ? AND gs IS NOT NULL AND source = ?",
        (flight_id, posenc.SOURCE_TO_CODE["mlat"]),
    ).fetchall()
    if len(mlat_gs) >= config.MLAT_OUTLIER_MIN_READINGS:
        gs_sorted = sorted(r[1] for r in mlat_gs)
        p75 = statistics.quantiles(gs_sorted, n=4)[2]
        # W-4 (Audit 2026-06-01): skip the filter when p75 == 0. Otherwise
        # threshold collapses to 0 and `gs > threshold` matches every positive
        # reading — wiping legitimate taxi/takeoff-roll fixes from a flight
        # whose GS distribution is mostly zeros (ground movement, low feed).
        if p75 > 0:
            threshold = p75 * config.MLAT_OUTLIER_FACTOR
            outlier_ids = [r[0] for r in mlat_gs if r[1] > threshold]
            if outlier_ids:
                placeholders = ",".join("?" * len(outlier_ids))
                conn.execute(
                    f"UPDATE positions SET gs = NULL WHERE id IN ({placeholders})",
                    outlier_ids,
                )
                new_max = conn.execute(
                    "SELECT MAX(gs) / 10.0 FROM positions WHERE flight_id = ? AND gs IS NOT NULL",
                    (flight_id,),
                ).fetchone()[0]
                conn.execute(
                    "UPDATE flights SET max_gs = ? WHERE id = ?", (new_max, flight_id)
                )
                log.debug(
                    "MLAT GS outlier: nulled %d position(s) for flight %d "
                    "(p75=%.1f kts, threshold=%.1f kts)",
                    len(outlier_ids), flight_id, p75, threshold,
                )

    primary = _primary_source(row["adsb_positions"], row["mlat_positions"], total)
    conn.execute(
        "UPDATE flights SET primary_source = ? WHERE id = ?",
        (primary, flight_id),
    )
    route_enricher.copy_cached_route(conn, flight_id)
    return state.get("rollup_hold") or ()


def _insert_position(
    conn: sqlite3.Connection,
    flight_id: int,
    ts: int,
    lat: float,
    lon: float,
    alt_baro,
    alt_geom,
    gs,
    track,
    baro_rate,
    rssi,
    source_type,
) -> None:
    conn.execute(
        """
        INSERT INTO positions
            (flight_id, ts, lat, lon, alt_baro, alt_geom,
             gs, track, baro_rate, rssi, source)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            flight_id, ts, posenc.enc5(lat), posenc.enc5(lon), alt_baro, alt_geom,
            posenc.enc1(gs), posenc.enc1(track), baro_rate, posenc.enc1(rssi),
            posenc.encode_source(source_type),
        ),
    )


def _update_flight_agg(
    conn: sqlite3.Connection,
    flight_id: int,
    icao: str,
    pos_ts: int,
    callsign,
    registration,
    aircraft_type,
    squawk,
    lat: float,
    lon: float,
    alt: int | None,
    gs,
    rssi,
    source_type: str | None,
    distance_nm: float | None,
    distance_bearing: float | None,
    category=None,
) -> None:
    """Update aggregate columns on the flights row.

    `category` uses COALESCE(existing, new) like callsign/registration —
    readsb often emits `category` only after the first position, and we
    want to capture it whenever it first appears in the flight."""
    adsb_inc = 1 if _is_adsb(source_type) else 0
    mlat_inc = 1 if _is_mlat(source_type) else 0

    conn.execute(
        """
        UPDATE flights SET
            last_seen        = MAX(last_seen, ?),
            callsign         = COALESCE(callsign, ?),
            registration     = COALESCE(registration, ?),
            aircraft_type    = COALESCE(aircraft_type, ?),
            squawk           = COALESCE(?, squawk),
            category         = COALESCE(category, ?),
            max_alt_baro     = CASE WHEN ? IS NOT NULL AND (max_alt_baro IS NULL OR ? > max_alt_baro)
                                    THEN ? ELSE max_alt_baro END,
            max_gs           = CASE WHEN ? IS NOT NULL AND (max_gs IS NULL OR ? > max_gs)
                                    THEN ? ELSE max_gs END,
            min_rssi         = CASE WHEN ? IS NOT NULL AND (min_rssi IS NULL OR ? < min_rssi)
                                    THEN ? ELSE min_rssi END,
            max_rssi         = CASE WHEN ? IS NOT NULL AND (max_rssi IS NULL OR ? > max_rssi)
                                    THEN ? ELSE max_rssi END,
            max_distance_nm  = CASE WHEN ? IS NOT NULL AND (max_distance_nm IS NULL OR ? > max_distance_nm)
                                    THEN ? ELSE max_distance_nm END,
            max_distance_bearing = CASE WHEN ? IS NOT NULL AND (max_distance_nm IS NULL OR ? > max_distance_nm)
                                    THEN ? ELSE max_distance_bearing END,
            total_positions  = total_positions + 1,
            adsb_positions   = adsb_positions + ?,
            mlat_positions   = mlat_positions + ?,
            lat_min = CASE WHEN lat_min IS NULL OR ? < lat_min THEN ? ELSE lat_min END,
            lat_max = CASE WHEN lat_max IS NULL OR ? > lat_max THEN ? ELSE lat_max END,
            lon_min = CASE WHEN lon_min IS NULL OR ? < lon_min THEN ? ELSE lon_min END,
            lon_max = CASE WHEN lon_max IS NULL OR ? > lon_max THEN ? ELSE lon_max END
        WHERE id = ?
        """,
        (
            pos_ts,
            callsign, registration, aircraft_type, squawk, category,
            alt, alt, alt,
            gs, gs, gs,
            rssi, rssi, rssi,
            rssi, rssi, rssi,
            distance_nm, distance_nm, distance_nm,
            distance_nm, distance_nm, distance_bearing,
            adsb_inc, mlat_inc,
            lat, lat,
            lat, lat,
            lon, lon,
            lon, lon,
            flight_id,
        ),
    )
    _active[icao]["last_seen"] = pos_ts


# ---------------------------------------------------------------------------
# Core poll
# ---------------------------------------------------------------------------

_last_mtime: float = 0.0
# readsb rewrites the file every second; unchanged for this long means it hangs.
_FEED_STALE_SEC = 60
_feed_changed_at = 0.0      # monotonic time of the last new snapshot
_feed_unreadable = OutageLog(log, "aircraft.json cannot be read")
_feed_stale = OutageLog(log, "aircraft.json is not being updated")


def _read_aircraft_json() -> dict | None:
    """Read and parse aircraft.json; return None if unchanged or unreadable.
    An unchanged file is normal between two readsb writes, so only a file that
    stays unchanged for `_FEED_STALE_SEC` is reported."""
    global _last_mtime, _feed_changed_at
    try:
        st = os.stat(config.AIRCRAFT_JSON)
        if st.st_mtime == _last_mtime:
            if time.monotonic() - _feed_changed_at > _FEED_STALE_SEC:
                _feed_stale.failed("readsb may be hanging")
            return None
        with open(config.AIRCRAFT_JSON) as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:     # ValueError: bad JSON or encoding
        _feed_unreadable.failed(exc)
        return None

    _feed_unreadable.ok()
    _feed_stale.ok()
    _last_mtime = st.st_mtime
    _feed_changed_at = time.monotonic()
    return data


# Audit 17: expected tuple length per notification kind (1 kind tag + N args).
# The producer in _poll builds these positionally; asserting the arity here
# turns a future field-reorder/misalignment into a visible, dropped-with-warning
# event instead of silently passing the wrong args to a Telegram caption builder.
# "txt" = (kind, html text); "sum" = (kind, html text, ISO date): the daily
# summary, whose date is recorded once Telegram has accepted it.
_NOTIFY_ARITY = {"mil": 7, "int": 7, "anon": 7, "sqk": 6, "wl": 9, "txt": 2, "sum": 3}

# Waits before each retry of an alert that failed for a passing reason, about
# four hours in all. A longer `retry_after` from Telegram wins.
_RETRY_DELAYS_SEC = (30, 120, 600, 1800, 3600, 3600, 3600)
# Alerts waiting for a retry; beyond this, new failures are dropped.
_RETRY_MAX_WAITING = 500


def _dispatch_one(item: tuple) -> object:
    """Dispatch a single queued notification and return the send result
    (`notifier.RetryLater` = worth another try).  Exceptions are caller's
    responsibility (the consumer logs and continues)."""
    kind = item[0]
    expected = _NOTIFY_ARITY.get(kind)
    if expected is not None and len(item) != expected:
        log.warning(
            "_dispatch_one: kind=%r expected %d fields, got %d — dropping",
            kind, expected, len(item),
        )
        return False
    if kind == "mil":
        return notifier.notify_military(item[1], item[2], item[3], item[4], item[5], item[6])
    elif kind == "int":
        return notifier.notify_interesting(item[1], item[2], item[3], item[4], item[5], item[6])
    elif kind == "anon":
        return notifier.notify_anonymous(item[1], item[2], item[3], item[4], item[5], item[6])
    elif kind == "sqk":
        return notifier.notify_squawk(item[1], item[2], item[3], item[4], item[5])
    elif kind == "wl":
        return notifier.notify_watchlist(item[1], item[2], item[3], item[4], item[5],
                                         item[6], item[7], item[8])
    elif kind == "txt":
        return notifier._send(item[1])
    elif kind == "sum":
        result = notifier._send(item[1])
        if result:
            _record_summary_sent(item[2])
        return result
    else:
        # Audit-13 A13-027: previously this silently dropped the notification.
        # A typo or future-version kind now surfaces in journalctl so the
        # alert loss is at least visible.
        log.warning("_dispatch_one: unknown notification kind=%r — dropping", kind)
        return False


class _RetryQueue:
    """Alerts waiting for another try. Used by the consumer thread only."""

    def __init__(self) -> None:
        # (due monotonic, tie-breaker, retries done, first failure epoch, item)
        self._heap: list[tuple[float, int, int, float, tuple]] = []
        self._seq = itertools.count()

    def __len__(self) -> int:
        return len(self._heap)

    def wait(self) -> float | None:
        """Seconds until the next retry is due; None when nothing waits."""
        return max(0.0, self._heap[0][0] - time.monotonic()) if self._heap else None

    def add(self, item: tuple, after: float, tries: int = 0,
            since: float | None = None) -> None:
        if tries >= len(_RETRY_DELAYS_SEC) or len(self._heap) >= _RETRY_MAX_WAITING:
            log.warning("Giving up on an undelivered %s alert after %d tries",
                        item[0], tries + 1)
            return
        due = time.monotonic() + max(after, _RETRY_DELAYS_SEC[tries])
        heapq.heappush(self._heap, (due, next(self._seq), tries + 1,
                                    time.time() if since is None else since, item))

    def retry_due(self) -> None:
        """Send the alert that has waited longest past its time."""
        _, _, tries, since, item = heapq.heappop(self._heap)
        notifier._thread_local.delayed_since = since
        try:
            result = _dispatch_logged(item)
        finally:
            notifier._thread_local.delayed_since = None
        if isinstance(result, notifier.RetryLater):
            self.add(item, result.after, tries, since)


def _dispatch_logged(item: tuple) -> object:
    try:
        return _dispatch_one(item)
    except Exception:
        log.exception("Notification dispatch error")
        return False


def _notification_consumer() -> None:
    """Long-lived daemon: pull items off the notification queue and dispatch
    them serially.  A send that fails for a passing reason goes to a
    `_RetryQueue`, so it never holds up the alerts behind it.  Opens one sqlite connection at startup and stashes it on
    ``notifier._thread_local`` so every call to ``notifier._get_photo_result``
    in this thread reuses it instead of reopening per alert.  A None sentinel
    breaks the loop (used for graceful shutdown / test teardown)."""
    conn = None
    if config.DB_PATH:
        try:
            conn = database.connect(config.DB_PATH)
        except Exception:
            log.exception("Consumer failed to open DB connection; "
                          "falling back to per-alert connections")
            conn = None
    if conn is not None:
        notifier._thread_local.conn = conn
    try:
        retries = _RetryQueue()
        while True:
            try:
                item = _notification_queue.get(timeout=retries.wait())
            except queue.Empty:
                retries.retry_due()
                continue
            try:
                if item is None:
                    if len(retries):
                        log.warning("Stopping with %d undelivered alert(s)", len(retries))
                    return
                result = _dispatch_logged(item)
                if isinstance(result, notifier.RetryLater):
                    retries.add(item, result.after)
            finally:
                _notification_queue.task_done()
    finally:
        if conn is not None:
            try:
                del notifier._thread_local.conn
            except AttributeError:
                pass
            conn.close()


def start_notification_consumer() -> threading.Thread:
    """Idempotently start the consumer thread.  Returns the thread."""
    global _consumer_thread, _notifications_thread
    if _consumer_thread is not None and _consumer_thread.is_alive():
        return _consumer_thread
    t = threading.Thread(
        target=_notification_consumer, daemon=True, name="tg-dispatch",
    )
    _consumer_thread = t
    _notifications_thread = t
    t.start()
    return t


def _drain_notifications(timeout: float = 1.0) -> None:
    """Block (busy-wait) until all queued notifications have been processed.
    Used by tests after triggering ``_poll()``.  Returns silently after
    *timeout* seconds even if work remains."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _notification_queue.unfinished_tasks == 0:
            return
        time.sleep(0.01)


def _enqueue_alert(item: tuple) -> bool:
    """Enqueue one alert for the dispatch consumer from the poll hot path.
    Returns False when it was dropped.

    Non-blocking by contract: this runs inside ``_poll()`` and a blocking
    ``put`` on a full queue could stall for as long as the consumer takes to
    drain one item (a DB lookup + up to a ~10 MB photo download) — long enough
    to miss the systemd watchdog and get the service killed. When the bounded
    queue is full we shed load: drop the alert and log a warning (PERF-3).
    """
    try:
        _notification_queue.put_nowait(item)
        return True
    except queue.Full:
        log.warning("notification queue full; dropping %s alert", item[0])
        return False


def stop_notification_consumer(timeout: float = 5.0) -> None:
    """Drain the notification queue, post the sentinel, and join the
    consumer thread. Audit-12 #145 — the consumer is a daemon thread the
    interpreter would otherwise kill abruptly at process exit, dropping
    any Telegram alerts queued by the last `_poll()` before SIGTERM.

    Idempotent and safe to call when the consumer was never started."""
    global _consumer_thread
    t = _consumer_thread
    if t is None or not t.is_alive():
        return
    # Process anything queued before we ask the consumer to stop. Give
    # half the budget to draining real work; the rest to the post-sentinel
    # join.
    deadline = time.monotonic() + timeout
    _drain_notifications(timeout=max(0.1, timeout / 2))
    try:
        # Bounded: during a Telegram outage the queue can be full and the
        # consumer busy in a send, and the service must still stop in time.
        _notification_queue.put(None, timeout=max(0.1, deadline - time.monotonic()))
    except queue.Full:
        log.warning("Alert queue still full at shutdown; its alerts are lost")
        return
    t.join(timeout=max(0.1, deadline - time.monotonic()))
    if not t.is_alive():
        _consumer_thread = None


# ── Feed bounds (A2611-02) ──────────────────────────────────────────────────
# Out-of-range numeric fields are corrupt-feed noise and are nulled, like
# track/rssi. Schema v6 stores them as INTEGERs, so an unbounded value (a
# finite 1e300 coerces to a huge int) overflows SQLite's 64-bit column at
# bind time.
_ALT_MIN_FT = -2_000          # below any real baro/geom altitude
_ALT_MAX_FT = 150_000         # above stratospheric balloons
_BARO_RATE_MAX_FPM = 50_000
# readsb never reports a negative seen_pos; tolerate rounding jitter only —
# a real negative value would stamp the fix in the future, and the strict
# `pos_ts < last_pos_ts` skip would then drop every real fix until then.
_SEEN_POS_NEG_TOLERANCE_SEC = 1.0
_FEED_NOW_MAX = 2 ** 32       # a feed `now` at/above this is corrupt
# A feed `now` further ahead of the wall clock than this (a corrupt or foreign
# file — readsb writes `now` from this host's clock) is distrusted too: it would
# stamp positions in the future, and the strict `pos_ts < last_pos_ts` skip
# would then drop every real fix until the wall clock caught up. Small skew
# stays honoured; a past `now` is always accepted. A wall-clock step backwards
# leaves already-stored future stamps in `_active`: covered by the poll-start
# close (`_CLOCK_STEP_BACK_TOL_SEC`).
_FEED_NOW_FUTURE_TOL_SEC = 120
# An open flight stamped (`last_pos_ts` / `last_seen`) further ahead of the wall
# clock than this is closed at the start of the next poll: the clock stepped
# back (NTP correcting a clock that ran ahead, also seen after a restart via
# `_load_active`), so the strict skip would drop every real fix and the expiry
# loop would see a negative age until the clock caught up. Must stay >=
# `_FEED_NOW_FUTURE_TOL_SEC`: the feed-`now` guard lets a `now` up to wall+120
# through, so legitimately stored stamps are at most an earlier wall reading
# +120 and, with the strict `>`, the two guards never fight. The larger
# tolerance lets a small step heal by itself (fixes dropped for a few seconds,
# same flight continues) instead of splitting the flight. Accepted: the closed
# flight keeps its future `flights.last_seen` (`_update_flight_agg` only ever
# raises it, `MAX(last_seen, ?)`);
# closing beats re-basing, which would leave `last_seen` in the future forever,
# put non-monotonic positions into one flight, and misfire the ghost filter
# (clamped `last_pos_ts` paired with the future fix's lat/lon).
_CLOCK_STEP_BACK_TOL_SEC = 300
_FEED_NOW_LOG_INTERVAL_SEC = 600

# ── Per-aircraft isolation (A2611-01) ───────────────────────────────────────
# Each aircraft is ingested inside a SAVEPOINT; an unexpected error rolls back
# that aircraft only. sqlite errors that describe the environment rather than
# one aircraft's data (locked/busy after busy_timeout, disk I/O, corruption —
# `_is_env_db_error`) abort the whole poll instead: isolating them would make
# every aircraft wait out the 30 s busy_timeout in turn, or keep writing over
# a failing disk.
_SAVEPOINT = "rsbs_ac"
_INGEST_ERR_LOG_INTERVAL_SEC = 600
_INGEST_ERR_LOG_MAX_KEYS = 1000
_SKIP_SUMMARY_INTERVAL_SEC = 60
# key (icao / raw hex) → monotonic time of the last logged traceback
_ingest_err_logged: dict[str, float] = {}
_skip_summary_logged_at: float | None = None
# monotonic time of the last logged bad-feed-`now` warning (shared limiter)
_feed_now_logged_at: float | None = None


class _Sample(NamedTuple):
    """One validated aircraft.json entry (output of `_parse_aircraft`)."""
    icao: str
    pos_ts: int
    lat: float
    lon: float
    source_type: str | None
    callsign: str | None
    registration: str | None
    aircraft_type: str | None
    squawk: str | None
    category: str | None
    alt_baro: int | None
    alt_geom: int | None
    gs: float | None
    track: float | None
    baro_rate: int | None
    rssi: float | None


def _is_env_db_error(exc: BaseException) -> bool:
    """True for sqlite errors about the database itself, not the data."""
    return (isinstance(exc, (sqlite3.OperationalError, sqlite3.InternalError))
            or type(exc) is sqlite3.DatabaseError)   # e.g. "malformed"


def _log_ingest_error(key: str, what: str) -> None:
    """Log the current exception with a traceback at most once per key per
    `_INGEST_ERR_LOG_INTERVAL_SEC`; repeats go to DEBUG. A bad aircraft stays
    in view for minutes and would otherwise log a traceback every poll.
    Call from inside an ``except`` block."""
    now = time.monotonic()
    last = _ingest_err_logged.get(key)
    if last is not None and now - last < _INGEST_ERR_LOG_INTERVAL_SEC:
        log.debug("%s for %s (repeat)", what, key, exc_info=True)
        return
    if len(_ingest_err_logged) >= _INGEST_ERR_LOG_MAX_KEYS:
        cutoff = now - _INGEST_ERR_LOG_INTERVAL_SEC
        for k in [k for k, t in _ingest_err_logged.items() if t < cutoff]:
            del _ingest_err_logged[k]
        if len(_ingest_err_logged) >= _INGEST_ERR_LOG_MAX_KEYS:
            _ingest_err_logged.clear()
    _ingest_err_logged[key] = now
    log.exception("%s for %s — skipped this poll", what, key)


def _log_skip_summary(skipped: int, total: int) -> None:
    """One WARNING line per `_SKIP_SUMMARY_INTERVAL_SEC` when aircraft were
    skipped, so a regression that fails *every* aircraft doesn't hide behind
    the per-key traceback limit."""
    global _skip_summary_logged_at
    now = time.monotonic()
    if (_skip_summary_logged_at is not None
            and now - _skip_summary_logged_at < _SKIP_SUMMARY_INTERVAL_SEC):
        return
    _skip_summary_logged_at = now
    log.warning("Poll: %d of %d aircraft skipped after errors", skipped, total)


def _log_bad_feed_now(what: str, value: float) -> None:
    """Rate-limited (one per `_FEED_NOW_LOG_INTERVAL_SEC`) warning for a feed
    `now` that is replaced by the wall clock — it recurs every poll while the
    condition lasts."""
    global _feed_now_logged_at
    now = time.monotonic()
    if (_feed_now_logged_at is not None
            and now - _feed_now_logged_at < _FEED_NOW_LOG_INTERVAL_SEC):
        return
    _feed_now_logged_at = now
    log.warning("aircraft.json 'now' is %s (%r) — using the wall clock",
                what, value)


def _entry_key(ac) -> str:
    """Log/rate-limit key for an entry that failed before it was parsed."""
    raw = ac.get("hex") if isinstance(ac, dict) else None
    return raw[:16] if isinstance(raw, str) and raw else "?"


def _parse_aircraft(ac, ref_time: float) -> _Sample | None:
    """Validate and coerce one aircraft.json entry; None = skip it.

    Pure: no DB access and no module state, so a failure here leaves nothing
    to undo."""
    # BE-6: a non-dict entry (string/None/int from a corrupt feed)
    # would raise on the first `ac.get(...)` — skip it per-entry.
    if not isinstance(ac, dict):
        return None
    # ── Strict-skip fields: any non-numeric / out-of-range value
    # for lat/lon/seen_pos/hex skips just this aircraft. All
    # coercion happens here, BEFORE the first DB write, so a
    # malformed record cannot leave a partial flight behind.
    # (Audit 2026-05-26: previously a string lat raised TypeError
    # at the `<=` comparison, swallowed by the outer except,
    # aborting the entire poll cycle.)
    lat = _coerce_float(ac.get("lat"))
    lon = _coerce_float(ac.get("lon"))
    if lat is None or lon is None:
        return None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None

    seen_pos = _coerce_float(ac.get("seen_pos"))
    if seen_pos is None or seen_pos > config.MAX_SEEN_POS_SEC:
        return None
    if seen_pos < 0:
        if seen_pos < -_SEEN_POS_NEG_TOLERANCE_SEC:
            return None
        seen_pos = 0.0
    pos_ts = int(ref_time - seen_pos)

    raw_hex = ac.get("hex", "")
    if not isinstance(raw_hex, str):
        return None
    is_mlat_hex = raw_hex.startswith("~")
    icao = raw_hex.lstrip("~").lower()
    if not _ICAO_RE.fullmatch(icao):
        return None
    if icao in ("000000", "ffffff"):  # ADS-B "no transponder" sentinels
        return None

    # PY-3 (Audit 2026-05-31): coerce to a bounded string before
    # use. A non-string `type` (dict/list/number) used to raise
    # sqlite3.ProgrammingError and roll back the whole poll. (v6:
    # the stored value is now a posenc int code, so oversize can't
    # bloat the table — unknown strings collapse to OTHER_CODE.)
    #
    # Behaviour change (code-review note): for a numeric `type`
    # value — not produced by stock readsb but possible from a
    # custom feed — the old path raised and the outer try/except
    # skipped that aircraft entry. The new path stores
    # source=NULL and processes the row. Downstream
    # `_is_adsb(None)` / `_is_mlat(None)` both return False, so
    # the position is counted as `other` rather than ADS-B or
    # MLAT. Record-and-degrade beats whole-poll rollback; if a
    # feed format ever emits numeric `type` codes routinely,
    # add an explicit mapping here.
    source_type = clean_short_text(ac.get("type"), 32)
    if is_mlat_hex and not source_type:
        source_type = "mlat"

    # ── Flexible fields: bad coercion becomes NULL, the record
    # still processes. Callsign/registration/squawk are strings
    # in the feed; non-string trash becomes None.
    callsign      = (ac.get("flight") or "").strip() or None \
        if isinstance(ac.get("flight"), str) else None
    if callsign and "@" in callsign:
        callsign = None
    # BE-8: cap every feed-supplied string at ingestion so a corrupt
    # feed can't store unbounded values into the flights row.
    callsign      = _cap(callsign, 16)
    registration  = _cap(ac.get("r"), 32)
    aircraft_type = _cap(ac.get("t"), 16)
    squawk        = _cap(ac.get("squawk"), 8)
    category      = _cap(ac.get("category"), 16)

    raw_alt = ac.get("alt_baro")
    if raw_alt == "ground":
        alt_baro = 0
    else:
        alt_baro = _coerce_int(raw_alt)
    alt_geom  = _coerce_int(ac.get("alt_geom"))
    gs        = _coerce_float(ac.get("gs"))
    track     = _coerce_float(ac.get("track"))
    baro_rate = _coerce_int(ac.get("baro_rate"))
    rssi      = _coerce_float(ac.get("rssi"))

    # Range-clamp numeric fields to physically plausible bounds.
    # Schema v6 stores these as (scaled) INTEGERs; a corrupt feed value
    # like 1e300 produces an int that overflows SQLite's 64-bit column at
    # bind time. Since A2611-02 (v2.34.2) that would only skip this aircraft
    # (per-aircraft SAVEPOINT), but nulling the field keeps its position.
    if track is not None and not (0.0 <= track <= 360.0):
        log.debug("Out-of-range track nulled for %s: %r", icao, track)
        track = None
    if rssi is not None and not (-200.0 <= rssi <= 100.0):
        log.debug("Out-of-range rssi nulled for %s: %r", icao, rssi)
        rssi = None
    if alt_baro is not None and not (_ALT_MIN_FT <= alt_baro <= _ALT_MAX_FT):
        log.debug("Out-of-range alt_baro nulled for %s: %r", icao, alt_baro)
        alt_baro = None
    if alt_geom is not None and not (_ALT_MIN_FT <= alt_geom <= _ALT_MAX_FT):
        log.debug("Out-of-range alt_geom nulled for %s: %r", icao, alt_geom)
        alt_geom = None
    if baro_rate is not None and abs(baro_rate) > _BARO_RATE_MAX_FPM:
        log.debug("Out-of-range baro_rate nulled for %s: %r", icao, baro_rate)
        baro_rate = None
    # The upper bound is the civil/military gs_limit in _ingest_aircraft
    # (it needs the aircraft_db flags); negative is never valid.
    if gs is not None and gs < 0:
        log.debug("Negative gs nulled for %s: %r", icao, gs)
        gs = None

    return _Sample(
        icao, pos_ts, lat, lon, source_type, callsign, registration,
        aircraft_type, squawk, category, alt_baro, alt_geom, gs, track,
        baro_rate, rssi,
    )


def _watchlist_hit(watchlist: list, *, icao, registration, callsign) -> tuple | None:
    """First ``(match_type, value, label)`` entry that matches, or None."""
    for entry in watchlist:
        if cleaners.watch_matches(entry[0], entry[1], icao=icao,
                                  registration=registration, callsign=callsign):
            return entry
    return None


def _queue_alerts(
    conn: sqlite3.Connection, icao: str, flight_id: int, flags: int,
    registration: str | None, callsign: str | None, type_desc: str | None,
    aircraft_type: str | None, squawk: str | None, distance_nm: float,
    watchlist: list, pending: list[tuple], notified_added: list[str],
) -> None:
    """Append this sample's alerts to *pending* (sent after the commit) and
    update the dedupe state, which rolls back with the savepoint."""
    # Military / interesting / anonymous: only on first-ever sighting of this ICAO.
    # Also fires mid-flight when ADSBx enricher confirms military status
    # (late-discovery: ADSBx polls every ~60s, may arrive after flight opens).
    # Precedence (highest first): military > interesting > anonymous. A
    # single ICAO gets at most one alert kind per first sighting.
    interest_mask = config.FLAG_MILITARY | config.FLAG_INTERESTING
    if config.TELEGRAM_ANONYMOUS_ALERT:
        interest_mask |= config.FLAG_ANONYMOUS
    if (flags & interest_mask) and icao not in _notified_icao:
        prev = conn.execute(
            "SELECT COUNT(*) FROM flights WHERE icao_hex = ? AND id != ?",
            (icao, flight_id),
        ).fetchone()[0]
        if prev == 0:
            if flags & config.FLAG_MILITARY:
                kind = "mil"
            elif flags & config.FLAG_INTERESTING:
                kind = "int"
            else:
                kind = "anon"
            pending.append(
                (kind, icao, registration, callsign, type_desc, aircraft_type, distance_nm)
            )
        _notified_icao.add(icao)
        notified_added.append(icao)

    # Emergency squawk: once per flight
    if squawk in notifier.EMERGENCY_SQUAWKS and flight_id not in _squawk_notified:
        _squawk_notified.add(flight_id)
        pending.append(("sqk", icao, registration, callsign, squawk, distance_nm))

    # Watchlist: once per flight, on the first sample that matches. That may
    # be a later one: the callsign often arrives after the first position, and
    # an entry can be added while the aircraft is in view.
    if not _active[icao]["wl_alerted"]:
        hit = _watchlist_hit(watchlist, icao=icao, registration=registration,
                             callsign=callsign)
        if hit is not None:
            _active[icao]["wl_alerted"] = True
            pending.append(
                ("wl", icao, registration, callsign, type_desc, aircraft_type,
                 distance_nm, hit[2], flight_id)
            )


def _ingest_aircraft(
    conn: sqlite3.Connection,
    s: _Sample,
    watchlist: list,
    tg: bool,
    pending: list[tuple],
    notified_added: list[str],
) -> list[tuple]:
    """Apply one parsed sample: flight open/gap-close, ghost/GS filters,
    position insert, aggregates, alert queueing.

    Runs inside the per-aircraft SAVEPOINT (`_ingest_isolated`). Returns the
    rollup samples ``(pos_ts, lat, lon, distance_nm, bearing)`` for the caller
    to add to the accumulator only after the savepoint is released; ``[]``
    when nothing is due. A2611-10: an accepted fix is held in
    ``_active[icao]["rollup_hold"]`` until the flight has MIN_POSITIONS_KEEP
    fixes (so `_close_flight` can no longer delete it as a stub); the whole
    hold is then released at once and later fixes pass straight through. A
    gap-close inside this call may also return the closed flight's remaining
    hold (a kept flagged stub), listed first. Every `_notified_icao` addition
    is also appended to *notified_added* so a poll-level rollback can undo
    it."""
    out: list[tuple] = []
    icao, pos_ts, lat, lon = s.icao, s.pos_ts, s.lat, s.lon
    source_type, callsign, squawk, category = (
        s.source_type, s.callsign, s.squawk, s.category)
    alt_baro, alt_geom, gs = s.alt_baro, s.alt_geom, s.gs
    track, baro_rate, rssi = s.track, s.baro_rate, s.rssi

    state = _active.get(icao)
    # Strict `<` (not `<=`): equal pos_ts is permitted here; the ghost
    # filter further down (`if dt <= 0: return out`) rejects it once we
    # know the prior fix — avoids divide-by-zero in implied-kts and
    # drops no-new-fix samples that readsb sometimes re-reports.
    # See _open_flight's last_pos_ts invariant.
    if state is not None and pos_ts < state["last_pos_ts"]:
        return out

    # Enrich with local aircraft_db (cached); always called to get flags
    registration, aircraft_type, type_desc, flags, found_in_db = _enrich(
        conn, icao, s.registration, s.aircraft_type
    )

    # Null impossible GS values; civil aircraft use a tighter limit than
    # military or unknown (not in aircraft_db) aircraft.
    if gs is not None:
        is_military = bool(flags & config.FLAG_MILITARY)
        gs_limit = (
            config.MAX_GS_MILITARY_KTS
            if (is_military or not found_in_db)
            else config.MAX_GS_CIVIL_KTS
        )
        if gs > gs_limit:
            log.debug(
                "Implausible GS nulled for %s: %.0f kts > %d kts limit",
                icao, gs, gs_limit,
            )
            gs = None

    # Distance and bearing from receiver
    distance_nm = haversine_nm(
        config.RECEIVER_LAT, config.RECEIVER_LON, lat, lon
    )
    distance_bearing = geo.bearing(
        config.RECEIVER_LAT, config.RECEIVER_LON, lat, lon
    )
    if distance_nm > config.RECEIVER_MAX_RANGE:
        return out

    # ----------------------------------------------------------------
    # Flight detection
    # ----------------------------------------------------------------
    is_new_flight = False
    if state is None:
        flight_id = _open_flight(
            conn, icao, pos_ts, callsign, registration, aircraft_type,
            squawk, category, lat, lon, alt_baro, gs, source_type,
            distance_nm, distance_bearing,
        )
        is_new_flight = True
    else:
        gap = pos_ts - state["last_seen"]
        if gap > config.FLIGHT_GAP_SEC:
            out.extend(_close_flight(conn, icao))
            flight_id = _open_flight(
                conn, icao, pos_ts, callsign, registration, aircraft_type,
                squawk, category, lat, lon, alt_baro, gs, source_type,
                distance_nm, distance_bearing,
            )
            is_new_flight = True
        else:
            flight_id = state["flight_id"]

    # ----------------------------------------------------------------
    # Ghost-position filter: reject teleporting ADS-B outliers
    # Audit 2026-05-25: filters MUST run before the notification block
    # so a rejected sample cannot queue an alert or mutate the dedupe
    # sets (`_notified_icao`, `_squawk_notified`). Previously a ghost
    # ADS-B jump carrying squawk 7x00 produced an emergency alert for
    # a position the collector then discarded, and locked the flight
    # out of future legitimate squawk alerts.
    # ----------------------------------------------------------------
    if not is_new_flight:
        prev_lat = state.get("last_lat")
        prev_lon = state.get("last_lon")
        dt = pos_ts - state["last_pos_ts"]
        if prev_lat is not None and prev_lon is not None:
            if dt <= 0:
                return out
            jump_nm = haversine_nm(prev_lat, prev_lon, lat, lon)
            implied_kts = jump_nm / (dt / 3600.0)
            if implied_kts > config.MAX_SPEED_KTS:
                log.debug(
                    "Ghost position rejected for %s: %.0f kts implied "
                    "(%.1f nm in %ds)",
                    icao, implied_kts, jump_nm, dt,
                )
                return out

            # Cross-validate reported GS against position-derived speed.
            # Only when dt is long enough (≥30s) to make the comparison
            # meaningful; shorter intervals have too much position noise.
            if (gs is not None and dt >= 30
                    and abs(gs - implied_kts) > config.MAX_GS_DEVIATION_KTS):
                log.debug(
                    "Implausible GS nulled for %s: reported %.0f kts vs "
                    "%.0f kts position-derived (%.0f kts apart)",
                    icao, gs, implied_kts, abs(gs - implied_kts),
                )
                gs = None

    # ----------------------------------------------------------------
    # MLAT GS acceleration filter: null single-sample spikes
    # ----------------------------------------------------------------
    if (gs is not None and _is_mlat(source_type)
            and not is_new_flight):
        prev_gs = state.get("last_gs")
        if prev_gs is not None:
            # Audit 17: measure acceleration over the interval since the
            # last *valid* GS, not the last sample. last_gs retains the
            # last trusted value across nulled samples, so pairing it
            # with last_pos_ts (which advances on every sample) would
            # divide a multi-interval gs-delta by a one-interval dt and
            # inflate accel. Fall back to last_pos_ts for pre-upgrade
            # state dicts that predate last_gs_ts.
            dt_gs = pos_ts - state.get("last_gs_ts", state["last_pos_ts"])
            if dt_gs > 0:
                accel = abs(gs - prev_gs) / dt_gs
                if accel > config.MAX_GS_ACCEL_KTS_S:
                    log.debug(
                        "MLAT GS spike nulled for %s: %.0f→%.0f kts "
                        "in %ds (%.1f kts/s > %.1f limit)",
                        icao, prev_gs, gs, dt_gs,
                        accel, config.MAX_GS_ACCEL_KTS_S,
                    )
                    gs = None

    # ----------------------------------------------------------------
    # Insert position and update aggregates
    # ----------------------------------------------------------------
    _insert_position(
        conn, flight_id, pos_ts,
        lat, lon, alt_baro, alt_geom,
        gs, track, baro_rate, rssi, source_type,
    )
    _update_flight_agg(
        conn, flight_id, icao, pos_ts,
        callsign, registration, aircraft_type, squawk,
        lat, lon, alt_baro, gs, rssi, source_type,
        distance_nm, distance_bearing,
        category=category,
    )
    _active[icao]["last_pos_ts"] = pos_ts
    _active[icao]["last_lat"] = lat
    _active[icao]["last_lon"] = lon
    if gs is not None:
        _active[icao]["last_gs"] = gs
        _active[icao]["last_gs_ts"] = pos_ts

    # After the ghost/GS filters and the position write, so a rejected sample
    # cannot produce a spurious alert or poison the dedupe sets.
    if tg:
        _queue_alerts(
            conn, icao, flight_id, flags, registration, callsign, type_desc,
            aircraft_type, squawk, distance_nm, watchlist, pending, notified_added)

    sample = (pos_ts, lat, lon, distance_nm, distance_bearing)
    hold = _active[icao]["rollup_hold"]
    if hold is None:
        out.append(sample)
    else:
        # Each inserted position yields exactly one sample, so len(hold) ==
        # flights.total_positions. Rebuild the tuple, never mutate it.
        hold = hold + (sample,)
        if len(hold) >= config.MIN_POSITIONS_KEEP:
            out.extend(hold)
            hold = None
        _active[icao]["rollup_hold"] = hold
    return out


def _restore_icao_state(icao: str, prev: dict | None, prev_in_sqk: bool) -> None:
    """Put `_active[icao]` and its `_squawk_notified` membership back to the
    snapshot taken before a rolled-back savepoint."""
    cur = _active.get(icao)
    prev_fid = prev["flight_id"] if prev is not None else None
    if cur is not None and cur["flight_id"] != prev_fid:
        _squawk_notified.discard(cur["flight_id"])   # flight opened, then undone
    if prev is None:
        _active.pop(icao, None)
        return
    _active[icao] = prev
    if prev_in_sqk:
        _squawk_notified.add(prev_fid)       # discarded by an undone close
    else:
        _squawk_notified.discard(prev_fid)   # added by an undone squawk alert


def _rollback_savepoint(conn: sqlite3.Connection, exc: Exception) -> None:
    """Undo the current per-aircraft savepoint, or re-raise *exc* when it
    must abort the whole poll: an environment error, or SQLite already rolled
    back the entire transaction (IOERR/FULL/NOMEM — carrying on would let the
    next write open a fresh implicit transaction and break poll atomicity)."""
    if _is_env_db_error(exc) or not conn.in_transaction:
        raise exc
    conn.execute(f"ROLLBACK TO {_SAVEPOINT}")
    conn.execute(f"RELEASE {_SAVEPOINT}")


def _ingest_isolated(
    conn: sqlite3.Connection,
    s: _Sample,
    watchlist: list,
    tg: bool,
    pending: list[tuple],
    notified_added: list[str],
) -> tuple[bool, list[tuple]]:
    """`_ingest_aircraft` inside a SAVEPOINT. Returns ``(ok, samples)``; on a
    data/code error the aircraft's DB writes, `_active` entry (rollup hold
    included), dedupe-set changes and queued alerts are rolled back and
    ``(False, [])`` returned."""
    icao = s.icao
    prev = _active.get(icao)
    prev = dict(prev) if prev is not None else None
    prev_in_sqk = prev is not None and prev["flight_id"] in _squawk_notified
    was_notified = icao in _notified_icao
    n_pending = len(pending)
    conn.execute(f"SAVEPOINT {_SAVEPOINT}")
    try:
        samples = _ingest_aircraft(conn, s, watchlist, tg, pending, notified_added)
        conn.execute(f"RELEASE {_SAVEPOINT}")
        return True, samples
    except Exception as exc:
        _rollback_savepoint(conn, exc)
        _restore_icao_state(icao, prev, prev_in_sqk)
        if not was_notified:
            _notified_icao.discard(icao)
        del pending[n_pending:]
        _log_ingest_error(icao, "Ingest error")
        return False, []


def _close_isolated(conn: sqlite3.Connection, icao: str) -> tuple[bool, tuple]:
    """Expiry close inside a SAVEPOINT. Returns ``(ok, samples)`` with the
    rollup samples `_close_flight` released. On a data/code error the flight
    stays open (DB, `_active` and its hold) and is retried next poll;
    returns ``(False, ())``."""
    prev = _active.get(icao)
    prev = dict(prev) if prev is not None else None
    prev_in_sqk = prev is not None and prev["flight_id"] in _squawk_notified
    conn.execute(f"SAVEPOINT {_SAVEPOINT}")
    try:
        samples = _close_flight(conn, icao)
        conn.execute(f"RELEASE {_SAVEPOINT}")
        return True, samples
    except Exception as exc:
        _rollback_savepoint(conn, exc)
        _restore_icao_state(icao, prev, prev_in_sqk)
        _log_ingest_error(icao, "Close error")
        return False, ()


# (match_type, value) pairs of skipped watchlist rows already logged, so a
# dead row is reported once per process rather than on every poll.
_watchlist_skip_logged: set[tuple] = set()


def _load_watchlist(conn) -> list[tuple[str, str, str | None]]:
    """Watchlist rows as ``(match_type, value, label)``, values re-normalised
    with the same rules as the API and the Telegram ``/watch`` command
    (A26-FU-1). Rows stored before validation existed that can never match
    (or, like an empty callsign prefix, would match everything) are skipped
    and logged once."""
    out = []
    for row in conn.execute("SELECT match_type, value, label FROM watchlist"):
        mt, raw = row["match_type"], row["value"]
        val = cleaners.valid_watch_value(mt, raw)
        if val is not None:
            out.append((mt, val, row["label"]))
        elif (mt, raw) not in _watchlist_skip_logged:
            _watchlist_skip_logged.add((mt, raw))
            log.warning("Watchlist entry skipped, it can never match: %s=%r "
                        "(delete it and add a valid one)", mt, raw)
    return out


def _parse_feed(data: object) -> tuple[list, float] | None:
    """``(aircraft list, reference time)`` of one aircraft.json snapshot, or
    None when there is no usable one."""
    if data is None:
        return None
    # BE-6 (Audit 2026-05-31): validate the top-level shape before touching it.
    # _read_aircraft_json returns whatever json.load produced — a corrupt feed
    # could be a list, number, or string.
    if not isinstance(data, dict):
        log.warning("aircraft.json top-level is %s, not an object — skipping poll",
                    type(data).__name__)
        return None

    ref_time = _coerce_float(data.get("now"))
    if ref_time is not None:
        if not (0 < ref_time < _FEED_NOW_MAX):
            _log_bad_feed_now("implausible", ref_time)
            ref_time = None
        elif ref_time > time.time() + _FEED_NOW_FUTURE_TOL_SEC:
            _log_bad_feed_now("ahead of the wall clock", ref_time)
            ref_time = None
    if ref_time is None:
        ref_time = time.time()
    aircraft_list = data.get("aircraft", [])
    if not isinstance(aircraft_list, list):
        log.warning("aircraft.json 'aircraft' is %s, not a list — skipping poll",
                    type(aircraft_list).__name__)
        return None
    return aircraft_list, ref_time


def _is_ahead(state: dict, now_epoch: int) -> bool:
    """Flight stamped ahead of the wall clock (the clock stepped back)."""
    return (max(state["last_pos_ts"], state["last_seen"])
            > now_epoch + _CLOCK_STEP_BACK_TOL_SEC)


def _is_expired(state: dict, now_epoch: int) -> bool:
    """Flight silent for longer than the gap that separates two flights."""
    return now_epoch - state["last_seen"] > config.FLIGHT_GAP_SEC


def _poll(conn: sqlite3.Connection) -> bool:
    """One collector cycle. Returns True when it committed changes to the
    database (the proof of working storage that `_RecordingWatch` needs)."""
    feed = _parse_feed(_read_aircraft_json())
    now_epoch = int(time.time())
    if feed is None:
        # No new snapshot: nothing to ingest, but open flights still end. With
        # readsb down they used to stay open until it came back.
        if not any(_is_ahead(st, now_epoch) or _is_expired(st, now_epoch)
                   for st in _active.values()):
            return False
        feed = [], time.time()
    aircraft_list, ref_time = feed
    changes_before = conn.total_changes
    # Notifications are queued here and sent after the transaction commits,
    # so network I/O never blocks or extends a DB write lock.
    tg = notifier.telegram_enabled()
    pending: list[tuple] = []

    # Load watchlist once per poll cycle (tiny table, negligible overhead)
    watchlist = _load_watchlist(conn) if tg else []

    acc = rollups.RollupAccumulator()
    # A2611-01: the in-memory state must roll back with the transaction —
    # otherwise `_active` keeps flight ids the rollback just removed, and
    # AUTOINCREMENT hands them out again (one aircraft's fixes land in
    # another's flight, or every poll fails on the FK until the gap passes).
    # The inner dicts hold scalars and immutable tuples (`rollup_hold`,
    # rebuilt never mutated in place), so a one-level copy is a snapshot.
    snap_active = {k: dict(v) for k, v in _active.items()}
    snap_sqk = set(_squawk_notified)
    notified_added: list[str] = []
    skipped = 0
    try:
        with conn:
            # Explicit outer transaction: in Python's legacy transaction mode
            # no implicit BEGIN precedes a SAVEPOINT, so the first per-aircraft
            # savepoint would itself be the outermost transaction and its
            # RELEASE would COMMIT that aircraft on its own.
            # IMMEDIATE, not deferred: under a deferred BEGIN the cache-miss
            # reads in _enrich open a read transaction, and the first INSERT's
            # read→write upgrade fails at once with "database is locked" when
            # another connection (enrichers, metrics, web watchlist) is
            # writing — SQLite skips the busy handler for that upgrade. Taking
            # the write lock up front waits out busy_timeout instead.
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            # Flights stamped ahead of the wall clock (clock stepped back):
            # close them before ingest so the new fixes open fresh flights.
            # Samples are kept — they match the stored positions.
            ahead = [h for h, st in _active.items() if _is_ahead(st, now_epoch)]
            closed_ahead = 0
            for icao in ahead:
                ok, samples = _close_isolated(conn, icao)
                if ok:
                    closed_ahead += 1
                    for sample in samples:
                        acc.add(*sample)
                else:
                    skipped += 1    # stays open; "Close error" logged, retried next poll
            if closed_ahead:
                log.warning("%d open flight(s) stamped ahead of the wall clock "
                            "(clock stepped back?) — closed", closed_ahead)
            for ac in aircraft_list:
                try:
                    s = _parse_aircraft(ac, ref_time)
                except Exception:
                    skipped += 1
                    _log_ingest_error(_entry_key(ac), "Parse error")
                    continue
                if s is None:
                    continue
                ok, samples = _ingest_isolated(
                    conn, s, watchlist, tg, pending, notified_added)
                if not ok:
                    skipped += 1
                else:
                    for sample in samples:
                        acc.add(*sample)

            # Close flights that have gone silent
            expired = [h for h, st in _active.items() if _is_expired(st, now_epoch)]
            closed = 0
            for icao in expired:
                ok, samples = _close_isolated(conn, icao)
                if ok:
                    closed += 1
                    for sample in samples:
                        acc.add(*sample)
                else:
                    skipped += 1
            if closed:
                log.debug("Closed %d expired flight(s)", closed)
            # Whole-poll on purpose: rollups and positions commit together.
            rollups.flush(conn, acc)
    except BaseException:
        _active.clear()
        _active.update(snap_active)
        _squawk_notified.clear()
        _squawk_notified.update(snap_sqk)
        _notified_icao.difference_update(notified_added)
        raise

    if skipped:
        _log_skip_summary(skipped, len(aircraft_list))

    # Enqueue alerts for the dispatch consumer.  Lazily start the consumer if
    # it isn't already running (production starts it in main(); tests may
    # invoke _poll without going through main()).
    if pending:
        if _consumer_thread is None or not _consumer_thread.is_alive():
            start_notification_consumer()
        for item in pending:
            _enqueue_alert(item)
    return conn.total_changes > changes_before


# ---------------------------------------------------------------------------
# Purge old positions
# ---------------------------------------------------------------------------

def _purge(conn: sqlite3.Connection) -> None:
    if config.RETENTION_DAYS <= 0:
        return
    if not rollups.ready(conn):
        # The one-time rollup backfill hasn't finished — purging now would
        # delete raw rows whose days aren't in grid_daily/coverage_daily yet,
        # permanently losing all-time heatmap/coverage history. The hourly
        # maintenance cycle retries after the backfill completes.
        log.info("Purge skipped: rollup backfill not finished yet")
        return
    cutoff = int(time.time()) - config.RETENTION_DAYS * 86400

    # 1) Delete expired positions in batches, committing between batches so
    #    the poll loop and web readers interleave. idx_positions_ts drives
    #    the subquery.
    deleted = 0
    while True:
        with conn:
            cur = conn.execute(
                "DELETE FROM positions WHERE id IN ("
                "  SELECT id FROM positions WHERE ts < ? LIMIT ?)",
                (cutoff, _PURGE_BATCH),
            )
        n = cur.rowcount
        deleted += n
        if n < _PURGE_BATCH:
            break
        time.sleep(0.2)
    if deleted:
        log.info("Purge: deleted %d expired positions", deleted)

    # 2) BE-7 (Audit 2026-05-31): a flight that *crosses* the cutoff (first_seen
    #    before, last_seen at/after) keeps some positions and loses others, so
    #    every position-derived aggregate goes stale — not just total_positions.
    #    Recompute the full aggregate set from the surviving rows. The crossing
    #    set is tiny in steady state (prior purges already dropped flights whose
    #    last_seen < cutoff, so first_seen < cutoff only matches boundary-spanning
    #    flights), so the per-flight full-position fetch is cheap. positions has
    #    no per-row distance column, so max_distance_nm/bearing are recomputed in
    #    Python via geo.haversine_nm/bearing against the receiver location.
    crossing_ids = [
        row[0]
        for row in conn.execute(
            "SELECT id FROM flights WHERE first_seen < ? AND last_seen >= ? "
            "AND id NOT IN (SELECT flight_id FROM active_flights)",
            (cutoff, cutoff),
        ).fetchall()
    ]
    for fid in crossing_ids:
        prows = conn.execute(
            "SELECT lat / 100000.0 AS lat, lon / 100000.0 AS lon, alt_baro, "
            "gs / 10.0 AS gs, rssi / 10.0 AS rssi, source "
            "FROM positions WHERE flight_id = ?",
            (fid,),
        ).fetchall()
        total = len(prows)
        if total == 0:
            # All positions purged — zero the count so step 4 drops it once its
            # last_seen is behind the cutoff too (this purge or a later one).
            with conn:
                conn.execute(
                    "UPDATE flights SET total_positions = 0 WHERE id = ?", (fid,)
                )
            continue
        adsb = mlat = 0
        max_gs = max_alt = min_rssi = max_rssi = None
        lat_min = lat_max = lon_min = lon_max = None
        max_dist = max_bearing = None
        for p in prows:
            st = posenc.decode_source(p["source"])
            if _is_adsb(st):
                adsb += 1
            elif _is_mlat(st):
                mlat += 1
            if p["gs"] is not None:
                max_gs = p["gs"] if max_gs is None else max(max_gs, p["gs"])
            if p["alt_baro"] is not None:
                max_alt = p["alt_baro"] if max_alt is None else max(max_alt, p["alt_baro"])
            if p["rssi"] is not None:
                min_rssi = p["rssi"] if min_rssi is None else min(min_rssi, p["rssi"])
                max_rssi = p["rssi"] if max_rssi is None else max(max_rssi, p["rssi"])
            lat_p, lon_p = p["lat"], p["lon"]
            if lat_p is not None and lon_p is not None:
                lat_min = lat_p if lat_min is None else min(lat_min, lat_p)
                lat_max = lat_p if lat_max is None else max(lat_max, lat_p)
                lon_min = lon_p if lon_min is None else min(lon_min, lon_p)
                lon_max = lon_p if lon_max is None else max(lon_max, lon_p)
                d = haversine_nm(config.RECEIVER_LAT, config.RECEIVER_LON, lat_p, lon_p)
                if max_dist is None or d > max_dist:
                    max_dist = d
                    max_bearing = geo.bearing(
                        config.RECEIVER_LAT, config.RECEIVER_LON, lat_p, lon_p
                    )
        primary = _primary_source(adsb, mlat, total)
        with conn:
            conn.execute(
                """
                UPDATE flights SET
                    total_positions = ?, adsb_positions = ?, mlat_positions = ?,
                    max_gs = ?, max_alt_baro = ?, min_rssi = ?, max_rssi = ?,
                    lat_min = ?, lat_max = ?, lon_min = ?, lon_max = ?,
                    max_distance_nm = ?, max_distance_bearing = ?, primary_source = ?
                WHERE id = ?
                """,
                (total, adsb, mlat, max_gs, max_alt, min_rssi, max_rssi,
                 lat_min, lat_max, lon_min, lon_max, max_dist, max_bearing,
                 primary, fid),
            )

    # 3) Audit-13 A13-013: previously the correlated COUNT(*) UPDATE
    #    inside `_purge` held the writer lock for minutes on a 200k+
    #    flights table. Batch the UPDATE so the lock is released
    #    between chunks and the watchdog/collector poll loop can
    #    interleave.
    batch_size = 500
    last_id = 0
    while True:
        ids = [
            row[0]
            for row in conn.execute(
                """
                SELECT id FROM flights
                WHERE id > ?
                  AND last_seen < ?
                  AND id NOT IN (SELECT flight_id FROM active_flights)
                ORDER BY id
                LIMIT ?
                """,
                (last_id, cutoff, batch_size),
            ).fetchall()
        ]
        if not ids:
            break
        placeholders = ",".join("?" * len(ids))
        with conn:
            conn.execute(
                f"""
                UPDATE flights
                SET total_positions = (
                    SELECT COUNT(*) FROM positions WHERE flight_id = flights.id
                )
                WHERE id IN ({placeholders})
                """,
                ids,
            )
        last_id = ids[-1]

    # 4) Drop flights that now have too few positions to be worth keeping.
    with conn:
        conn.execute(
            """
            DELETE FROM flights
            WHERE total_positions < ?
              AND id NOT IN (SELECT flight_id FROM active_flights)
              AND last_seen < ?
            """,
            (config.MIN_POSITIONS_KEEP, cutoff),
        )
    log.info("Purge complete (cutoff epoch %d)", cutoff)


def _run_maintenance(conn: sqlite3.Connection) -> None:
    """Hourly DB maintenance: retention purge, fine-rollup pruning,
    planner-statistics refresh.
    `PRAGMA optimize` is the SQLite-recommended periodic call — it re-ANALYZEs
    only tables whose content changed enough to matter, with an internal
    row-sample cap, so it's cheap even on the Pi."""
    _purge(conn)
    with conn:
        rollups.prune_fine(conn, int(time.time()))
    conn.execute("PRAGMA optimize")


# ---------------------------------------------------------------------------
# Notification helpers
# ---------------------------------------------------------------------------

def _load_notified(conn: sqlite3.Connection) -> None:
    """Pre-fill _notified_icao from DB so restarts don't re-alert for known
    aircraft.  Includes military/interesting (via aircraft_db.flags) AND
    non-ICAO anonymous addresses (computed at query time, no DB column), so
    toggling RSBS_TELEGRAM_ANONYMOUS_ALERT after a restart doesn't trigger a
    flood of historical first-sighting alerts."""
    anon_sql = icao_ranges.anonymous_flag_sql("u.icao_hex", 1)
    # Audit-13 A13-034: bulk `set.update(generator)` rather than per-row
    # `set.add` — one C-level call instead of N Python-level loops. On a
    # 200 k-flight DB this trims ~50 ms off collector startup.
    # BE-4 (Audit 2026-05-31): OR-merge adsbx_overrides.flags too. A flight
    # flagged military/interesting ONLY via airplanes.live (no aircraft_db row)
    # would otherwise be missing from the dedupe set, so a restart re-alerts
    # for it. Mirrors the OR-merge already used by web.py's flag expressions.
    # Dedupe FIRST, then join + evaluate: ~7 k distinct aircraft vs ~200 k
    # flight rows, and the anonymous-range CASE is ~10 KB of SQL per row —
    # 3.7 s → 0.55 s on the Pi, which runs before READY=1 (no polling yet).
    _notified_icao.update(
        row["icao_hex"]
        for row in conn.execute(
            f"""
            SELECT u.icao_hex
            FROM (SELECT DISTINCT icao_hex FROM flights) u
            LEFT JOIN aircraft_db adb ON adb.icao_hex = u.icao_hex
            LEFT JOIN adsbx_overrides axo ON axo.icao_hex = u.icao_hex
            WHERE ((COALESCE(adb.flags, 0) | COALESCE(axo.flags, 0)) & {config.FLAG_MILITARY | config.FLAG_INTERESTING}) != 0
               OR ({anon_sql}) != 0
            """
        )
    )
    log.info("Loaded %d previously-notified aircraft from DB", len(_notified_icao))


_summary_time_warned = False


def _parse_summary_time() -> tuple[int, int] | None:
    """Parse RSBS_SUMMARY_TIME into (hour, minute) or None if disabled/invalid."""
    global _summary_time_warned
    raw = config.TELEGRAM_SUMMARY_TIME.strip().lower()
    if raw in ("", "off"):
        return None
    parts = raw.split(":")
    if len(parts) != 2:
        if not _summary_time_warned:
            log.warning("Invalid RSBS_SUMMARY_TIME=%r — expected HH:MM, "
                        "\"off\", or empty string to disable", config.TELEGRAM_SUMMARY_TIME)
            _summary_time_warned = True
        return None
    try:
        h, m = int(parts[0]), int(parts[1])
    except ValueError:
        if not _summary_time_warned:
            log.warning("Invalid RSBS_SUMMARY_TIME=%r — expected HH:MM, "
                        "\"off\", or empty string to disable", config.TELEGRAM_SUMMARY_TIME)
            _summary_time_warned = True
        return None
    if not (0 <= h <= 23 and 0 <= m <= 59):
        if not _summary_time_warned:
            log.warning("Invalid RSBS_SUMMARY_TIME=%r — hour must be 0-23, "
                        "minute must be 0-59", config.TELEGRAM_SUMMARY_TIME)
            _summary_time_warned = True
        return None
    return h, m


_SUMMARY_META_KEY = "last_summary_date"
# Date of a summary handed to the dispatch queue but maybe not delivered yet.
_SUMMARY_PENDING_META_KEY = "pending_summary_date"


def _load_last_summary_date(conn: sqlite3.Connection) -> None:
    """Restore ``_last_summary_date`` from the ``meta`` table at startup so a
    restart after the summary time doesn't re-send the daily summary (the global
    is otherwise in-memory only). audit 2026-06-15.

    If today's summary window has already passed and there's no record of a send
    today, seed the gate to today so a mid-day (re)start does NOT *retroactively*
    fire — matching the pre-fix "no catch-up on restart" behavior. A live
    collector that merely runs through the target minute still fires, because its
    gate is yesterday's date and it crosses ``h:m`` while running. (review 2026-06-15)
    Exception (A2612-52): a summary that was queued today but never delivered,
    because Telegram was unreachable until the restart, is sent again.
    """
    global _last_summary_date
    try:
        stored = dict(tuple(r) for r in conn.execute(
            "SELECT key, value FROM meta WHERE key IN (?, ?)",
            (_SUMMARY_META_KEY, _SUMMARY_PENDING_META_KEY)))
    except sqlite3.Error:
        return
    sent = stored.get(_SUMMARY_META_KEY)
    if sent:
        try:
            _last_summary_date = datetime.date.fromisoformat(sent)
        except ValueError:
            log.warning("ignoring corrupt %s meta value: %r", _SUMMARY_META_KEY, sent)
            _last_summary_date = None

    parsed = _parse_summary_time()
    if parsed is not None:
        now = datetime.datetime.now()
        undelivered = stored.get(_SUMMARY_PENDING_META_KEY) == now.date().isoformat()
        if (_last_summary_date != now.date() and (now.hour, now.minute) >= parsed
                and not undelivered):
            _last_summary_date = now.date()


def _save_summary_date(conn: sqlite3.Connection, key: str, iso_date: str) -> None:
    """Persist a daily-summary date so it survives a collector restart."""
    try:
        with conn:
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                         (key, iso_date))
    except sqlite3.Error:
        log.exception("could not persist %s", key)


def _record_summary_sent(iso_date: str) -> None:
    """Runs on the dispatch thread, with that thread's connection."""
    conn = getattr(notifier._thread_local, "conn", None)
    if conn is None:
        log.warning("Summary of %s sent, but there is no database connection to "
                    "record it: a restart today would send it again", iso_date)
        return
    _save_summary_date(conn, _SUMMARY_META_KEY, iso_date)


def _check_daily_summary(conn: sqlite3.Connection) -> None:
    global _last_summary_date
    if not notifier.telegram_enabled():
        return
    parsed = _parse_summary_time()
    if parsed is None:
        return
    h, m = parsed
    now = datetime.datetime.now()
    # At-or-past, not exact-minute: the poll loop can be busy through the target
    # minute (e.g. mid-purge), which would silently drop that day's summary. Fire
    # on the first poll at/after h:m; the once-per-day gate + meta persistence
    # (survives restarts) prevent re-sends. audit 2026-06-15.
    # The gate closes when the summary is queued; the stored "sent" date
    # follows on delivery (`_record_summary_sent`).
    if now.date() != _last_summary_date and (now.hour, now.minute) >= (h, m):
        _last_summary_date = now.date()
        today = now.date().isoformat()
        _save_summary_date(conn, _SUMMARY_PENDING_META_KEY, today)
        try:
            _enqueue_alert(("sum", notifier.build_daily_summary(conn), today))
        except Exception:
            log.exception("Daily summary notification failed")


# ---------------------------------------------------------------------------
# Operator alerts: recording stopped, disk nearly full (A2612-53)
# ---------------------------------------------------------------------------

class _RecordingWatch:
    """Tells the operator when polls keep failing (broken or locked database,
    full disk). The service stays up and the watchdog happy in that state, so
    otherwise nobody would notice that nothing is being recorded."""
    ALERT_AFTER_SEC = 300
    ALERT_AFTER_POLLS = 10      # a few unrelated failures are not an outage
    REPEAT_SEND_SEC = 600       # wait before retrying an alert that did not go out
    LOG_EVERY_SEC = 600
    # Failures further apart than this belong to separate incidents. Polls with
    # nothing to write (empty sky) neither fail nor prove that writing works.
    STREAK_GAP_SEC = 600

    def __init__(self) -> None:
        self._since: float | None = None
        self._last = 0.0
        self._count = 0
        self._alerted = False
        self._next_send = 0.0
        self._logged: tuple[str, float] | None = None

    def failed(self, exc: Exception) -> None:
        """Call from the `except` block of a failed poll."""
        now = time.monotonic()
        if self._since is None or (
                not self._alerted and now - self._last > self.STREAK_GAP_SEC):
            self._since, self._count = now, 0
        self._last = now
        self._count += 1
        error = f"{type(exc).__name__}: {exc}"
        if (self._logged is None or self._logged[0] != error
                or now - self._logged[1] >= self.LOG_EVERY_SEC):
            log.exception("Poll error (%d in a row)", self._count)
            self._logged = (error, now)
        if (self._alerted or now < self._next_send
                or self._count < self.ALERT_AFTER_POLLS
                or now - self._since < self.ALERT_AFTER_SEC):
            return
        log.critical("Nothing recorded for %d min", (now - self._since) // 60)
        # Straight through _send: the dispatch thread may be stuck on the very
        # database that is failing.
        self._alerted = bool(notifier._send(
            "🛑 <b>readsbstats is not recording</b>\n"
            f"Every update has failed for {(now - self._since) // 60:.0f} min:\n"
            f"<code>{notifier._h(error)}</code>\n"
            "Check the disk and <code>journalctl -u readsbstats-collector</code>."
        ))
        self._next_send = now + self.REPEAT_SEND_SEC

    def committed(self) -> None:
        """Call after a poll that wrote to the database."""
        if self._since is None:
            return
        minutes = (time.monotonic() - self._since) // 60
        log.info("Recording again after %d failed poll(s)", self._count)
        if self._alerted:
            _enqueue_alert(("txt", "✅ <b>readsbstats is recording again</b>\n"
                                   f"It was down for {minutes:.0f} min."))
        self.__init__()


class _DiskWatch:
    """Warns once when the data disk is nearly full, then once a day."""
    CHECK_SEC = 600
    REPEAT_SEC = 24 * 3600
    REARM_FACTOR = 1.1      # free space must recover this far to alert afresh

    def __init__(self) -> None:
        self._next_check = 0.0
        self._alerted_at: float | None = None

    def check(self) -> None:
        now = time.monotonic()
        if not config.DISK_FREE_ALERT_GB > 0 or now < self._next_check:
            return
        self._next_check = now + self.CHECK_SEC
        folder = os.path.dirname(os.path.abspath(config.DB_PATH))
        try:
            free_gb = shutil.disk_usage(folder).free / 1024 ** 3
        except OSError as exc:
            log.warning("Cannot read the free space of %s: %s", folder, exc)
            return
        if free_gb >= config.DISK_FREE_ALERT_GB:
            if free_gb >= config.DISK_FREE_ALERT_GB * self.REARM_FACTOR:
                self._alerted_at = None
            return
        if self._alerted_at is not None and now - self._alerted_at < self.REPEAT_SEC:
            return
        self._alerted_at = now
        log.warning("Low disk space: %.1f GB free in %s", free_gb, folder)
        if notifier.telegram_enabled():
            _enqueue_alert(("txt", "⚠️ <b>Low disk space</b>\n"
                                   f"{free_gb:.1f} GB free on the data disk "
                                   f"(<code>{notifier._h(folder)}</code>). "
                                   "Recording stops when it is full."))


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

class StartupIntegrityError(RuntimeError):
    """Raised when the startup quick_check finds corruption or fails to run.

    Fatal for the collector: it alerts and exits without starting the poll
    loop, so a corrupt DB is never written to. The dirty sentinel is retained
    so the check repeats on the next boot until an operator recovers (see
    docs/operations.md).
    """


class StartupCheckInterrupted(Exception):
    """A shutdown signal arrived while the startup quick_check was running.

    Not an error: main() exits 0 without writing anything and keeps the dirty
    sentinel, so the check simply runs again on the next start.
    """


def _startup_integrity_check(conn: sqlite3.Connection, sentinel: pathlib.Path) -> None:
    """Run quick_check when previous shutdown was unclean.

    On a clean result: checkpoint the WAL and keep the sentinel (main() created
    it for this run; only a clean shutdown removes it, so a crash during this
    run is still detected next time). On
    corruption — or if quick_check itself fails to run — leave the sentinel in
    place and raise StartupIntegrityError so the caller fails closed instead of
    writing to a possibly-corrupt database. If a shutdown signal arrives
    mid-check, raise StartupCheckInterrupted (sentinel kept).

    The PRAGMA runs in a worker thread (startup_check) so systemd's start
    timeout is extended while it makes progress and SIGTERM stays responsive.
    """
    log.warning("Unclean shutdown detected; running PRAGMA quick_check…")
    try:
        rows = startup_check.run_quick_check(
            conn, label="collector",
            notify=lambda m: _sd_notify(m),
            stopping=lambda: not _running,
            max_sec=config.STARTUP_CHECK_MAX_SEC,
        )
    except Exception as exc:
        log.exception("quick_check failed to run")
        raise StartupIntegrityError("quick_check failed to run") from exc
    if rows is None:
        log.warning("quick_check interrupted by shutdown; sentinel kept")
        raise StartupCheckInterrupted
    if len(rows) == 1 and rows[0][0] == "ok":
        log.info("DB integrity check passed; checkpointing WAL")
        row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if row and row[0] > 0:
            log.debug("WAL checkpoint partial — %d page(s) pending (busy readers)", row[0])
        return
    issues = [r[0] for r in rows]
    log.critical(
        "DB CORRUPTION DETECTED after unclean shutdown (%d issue(s)): %s",
        len(issues), issues,
    )
    raise StartupIntegrityError(f"quick_check found {len(issues)} issue(s): {issues}")


def main() -> None:
    log.info(
        "Starting collector — DB: %s  source: %s  poll: %ds",
        config.DB_PATH, config.AIRCRAFT_JSON, config.POLL_INTERVAL_SEC,
    )

    _sentinel_existed = False
    try:
        _sentinel_existed = _SENTINEL.exists()
        _SENTINEL.touch()
    except OSError:
        log.warning("Cannot write sentinel file %s — skipping crash detection", _SENTINEL)

    # Verify integrity BEFORE init_db(): it writes (swap recovery, DDL,
    # migrations, INSERT), which must never touch a possibly-corrupt DB
    # (ADR-0007). A missing DB file never has a sentinel, so connect() creating
    # it first is harmless.
    conn = database.connect()

    if _sentinel_existed:
        try:
            _startup_integrity_check(conn, _SENTINEL)
        except StartupCheckInterrupted:
            # SIGTERM during the check: nothing was written, sentinel stays.
            conn.close()
            raise SystemExit(0)
        except StartupIntegrityError as exc:
            # Fail closed: do NOT load active flights, start background
            # threads, or enter the poll loop — writing to a corrupt DB would
            # compound the damage. Alert the operator and exit non-zero; the
            # sentinel is retained so the check repeats until recovery.
            alert = (
                "🛑 <b>readsbstats collector halted</b>\n"
                "DB integrity check failed after an unclean shutdown — refusing "
                "to start to avoid writing to a corrupt database.\n"
                f"<code>{notifier._h(str(exc))}</code>\n"
                "Recovery: restore from backup or run <code>sqlite3 .recover</code>, "
                "then delete the .dirty_shutdown sentinel (see docs/operations.md)."
            )
            try:
                notifier._send(alert)
            except Exception:
                log.exception("Failed to send DB integrity alert")
            _sd_notify("STATUS=DB integrity check failed — refusing to start")
            log.critical("Exiting (code 2): DB integrity check failed; sentinel retained")
            raise SystemExit(2)

    database.init_db()
    _load_active(conn)
    rollups.mark_live_start(conn, int(time.time()))
    if notifier.telegram_enabled():
        _load_notified(conn)
        _load_last_summary_date(conn)
        notifier.start_command_listener(config.DB_PATH)
    adsbx_enricher.start_background_enricher()
    # Audit 2026-06-01 W-3: route_enricher used to start in the web process,
    # making it a second writer alongside the collector. Move it here so the
    # single-writer model (collector owns SQLite writes) is restored.
    route_enricher.start_background_enricher()
    metrics_collector.start_metrics_collector()
    start_notification_consumer()
    _sd_notify("READY=1")

    # Heartbeat must be independent of _poll() — a write blocked on the
    # SQLite write lock during a background CREATE INDEX could otherwise
    # exceed WatchdogSec and have systemd kill the process.
    threading.Thread(target=_watchdog_loop, daemon=True).start()
    threading.Thread(target=database.run_background_migrations, daemon=True).start()

    last_purge = time.time()
    recording = _RecordingWatch()
    disk = _DiskWatch()

    while _running:
        t0 = time.time()
        try:
            if _poll(conn):
                recording.committed()
        except Exception as exc:
            recording.failed(exc)
        disk.check()

        if time.time() - last_purge >= config.PURGE_INTERVAL_SEC:
            try:
                _run_maintenance(conn)
            except Exception:
                log.exception("Maintenance error")
            last_purge = time.time()

        _check_daily_summary(conn)

        elapsed = time.time() - t0
        sleep_for = max(0.0, config.POLL_INTERVAL_SEC - elapsed)
        time.sleep(sleep_for)

    # A2611-11: open flights are deliberately NOT finalised — they stay in
    # active_flights and the next start continues them (_load_active); a long
    # stop is closed by the first poll's expiry loop.
    log.info("Leaving %d active flight(s) open for the next start", len(_active))
    # Drain queued Telegram alerts before tearing down (audit-12 #145).
    try:
        stop_notification_consumer(timeout=5.0)
    except Exception:
        log.exception("Error stopping notification consumer")
    conn.close()
    try:
        _SENTINEL.unlink(missing_ok=True)
    except OSError:
        pass
    log.info("Collector stopped")


if __name__ == "__main__":
    main()
