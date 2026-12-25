"""Aggregate statistics, personal records, polar range plot."""

from __future__ import annotations

import os
import time
from typing import NamedTuple

from fastapi import APIRouter, Query

from .. import cache, config, icao_ranges, schemas
from . import _deps


router = APIRouter()


@router.get("/api/stats", response_model=schemas.StatsResponse,
            response_model_exclude_unset=True)
def api_stats(
    from_ts: int | None = Query(None, alias="from", ge=-_deps.EPOCH_MAX, le=_deps.EPOCH_MAX),
    to_ts:   int | None = Query(None, alias="to",   ge=-_deps.EPOCH_MAX, le=_deps.EPOCH_MAX),
) -> dict:
    filtered = from_ts is not None or to_ts is not None
    cache_key = "stats" if not filtered else f"stats:{from_ts}:{to_ts}"
    cached = cache._get_cache(cache_key)
    if cached is not None:
        return cached
    # PERF-1: serialize the COLD compute under the same _stats_compute_lock the
    # all-time path uses — both filtered and all-time. A custom window is still a
    # ~15-query GROUP-BY pass, so N concurrent viewers of one window (or a burst
    # on "All time", or an overlap with the hourly prewarmer) would otherwise each
    # run it in full. The double-checked cache read inside the lock means warm-
    # cache hits never reach this lock (returned above), so it only serializes
    # cold computes — fine on a home LAN, and reusing the one lock keeps the path
    # simple (no per-key lock dict). Filtered and all-time share the lock, so a
    # cold "All time" briefly blocks a cold custom-window compute and vice versa;
    # acceptable given both are cache-fronted and rare.
    with cache._stats_compute_lock:
        # Re-read: another thread may have filled this exact key while we waited.
        cached = cache._get_cache(cache_key)
        if cached is not None:
            return cached
        result = _compute_stats_sync(from_ts, to_ts)
        cache._set_cache(cache_key, result)
        return result


# ---------------------------------------------------------------------------
# Shared aggregate-column SQL for the main /api/stats aggregation, referenced by
# BOTH the unfiltered (all-time) and filtered (windowed) queries so the ~17
# columns can't drift between them. Static SQL — no interpolation, no params.
# ---------------------------------------------------------------------------
_STATS_AGG_COLS = """
    COUNT(*)                                                          AS total_flights,
    SUM(total_positions)                                              AS total_positions,
    COUNT(DISTINCT icao_hex)                                          AS unique_aircraft,
    COUNT(DISTINCT CASE
        WHEN callsign IS NOT NULL AND callsign != '' AND length(callsign) >= 3
        THEN substr(callsign,1,3) END)                                AS unique_airlines,
    MIN(first_seen)                                                   AS oldest_flight,
    ROUND(100.0 * SUM(adsb_positions) / NULLIF(SUM(total_positions),0), 1) AS adsb_pct,
    ROUND(100.0 * SUM(mlat_positions) / NULLIF(SUM(total_positions),0), 1) AS mlat_pct,
    SUM(CASE WHEN max_alt_baro >= 0     AND max_alt_baro < 1000  THEN 1 ELSE 0 END) AS alt_0_1k,
    SUM(CASE WHEN max_alt_baro >= 1000  AND max_alt_baro < 5000  THEN 1 ELSE 0 END) AS alt_1k_5k,
    SUM(CASE WHEN max_alt_baro >= 5000  AND max_alt_baro < 10000 THEN 1 ELSE 0 END) AS alt_5k_10k,
    SUM(CASE WHEN max_alt_baro >= 10000 AND max_alt_baro < 20000 THEN 1 ELSE 0 END) AS alt_10k_20k,
    SUM(CASE WHEN max_alt_baro >= 20000 AND max_alt_baro < 30000 THEN 1 ELSE 0 END) AS alt_20k_30k,
    SUM(CASE WHEN max_alt_baro >= 30000 AND max_alt_baro < 40000 THEN 1 ELSE 0 END) AS alt_30k_40k,
    SUM(CASE WHEN max_alt_baro >= 40000 THEN 1 ELSE 0 END)           AS alt_40k_plus,
    SUM(CASE WHEN squawk = '7700' THEN 1 ELSE 0 END)                 AS squawk_7700,
    SUM(CASE WHEN squawk = '7600' THEN 1 ELSE 0 END)                 AS squawk_7600,
    SUM(CASE WHEN squawk = '7500' THEN 1 ELSE 0 END)                 AS squawk_7500
"""

# Relative-window flight counts — appended to the UNFILTERED aggregation only
# (the filtered path reads these from a separate `live` query over all flights).
# Six bound params, in order:
#   cutoff_24h, cutoff_7d, cutoff_prev_24h, cutoff_24h, cutoff_prev_7d, cutoff_7d
# Audit 2026-06-01 S: half-open [lo, hi) — matches _build_date_filter and avoids
# double-counting at the per-second cutoff boundary.
_STATS_REL_COLS = """
    SUM(CASE WHEN first_seen >= ? THEN 1 ELSE 0 END)                    AS flights_24h,
    SUM(CASE WHEN first_seen >= ? THEN 1 ELSE 0 END)                    AS flights_7d,
    SUM(CASE WHEN first_seen >= ? AND first_seen < ? THEN 1 ELSE 0 END) AS flights_prev_24h,
    SUM(CASE WHEN first_seen >= ? AND first_seen < ? THEN 1 ELSE 0 END) AS flights_prev_7d
"""


class _StatsCtx(NamedTuple):
    """Window context threaded into the per-section helpers below.

    Holds the half-open date-filter fragments (built from `_build_date_filter`)
    plus the relative cutoffs / window bounds. **Helpers must read time-derived
    values FROM here** — never recompute `now`/cutoffs inside a helper, or the
    relative-window counts drift from the rest of the payload.
    """
    filtered: bool
    fw: str       # "WHERE first_seen >= ? AND first_seen < ?" (unaliased) or ""
    fjw: str      # "WHERE f.first_seen ..." (aliased) or ""
    fjwa: str     # "AND f.first_seen ..." (aliased, appended to a WHERE) or ""
    fp: tuple     # bound params for the fragments
    ts_lo: int    # window bounds (meaningful only when filtered)
    ts_hi: int
    cutoff_24h: int
    cutoff_30d: int


# ---------------------------------------------------------------------------
# Per-section helpers — each runs one independent sub-query and returns its
# slice of the /api/stats payload. Kept module-private and split out of the
# 500-LoC _compute_stats_sync orchestrator (the tightly-coupled aggregation
# core stays inline in the orchestrator). Convention mirrors api/map.py's
# _compute_*_sync helpers.
# ---------------------------------------------------------------------------

# A2612-57: flags and country depend only on the aircraft, but their SQL (an
# ICAO-range CASE of several KB) is slow, so it must not run once per flight.
# These sections count flights per aircraft first. MATERIALIZED keeps SQLite
# from folding the counting step back into the outer query.

def _stats_flags(conn, ctx: _StatsCtx) -> dict:
    """Military / interesting / anonymous flight counts (OR-merging
    tar1090-db + ADSBx flags)."""
    mil, intr, anon = config.FLAG_MILITARY, config.FLAG_INTERESTING, config.FLAG_ANONYMOUS
    row = conn.execute(
        f"""
        WITH per_aircraft AS MATERIALIZED (
            SELECT icao_hex, COUNT(*) AS flights
            FROM flights {ctx.fw}
            GROUP BY icao_hex
        ),
        flagged AS MATERIALIZED (
            SELECT f.flights, {_deps._FLAGS_EXPR_F} AS flags
            FROM per_aircraft f {_deps._ENRICH_JOIN}
        )
        SELECT
            SUM(CASE WHEN flags & {mil} THEN flights END)               AS military,
            SUM(CASE WHEN flags & {intr} AND NOT flags & {mil}
                     THEN flights END)                                  AS interesting,
            SUM(CASE WHEN flags & {anon} AND NOT flags & {mil | intr}
                     THEN flights END)                                  AS anonymous
        FROM flagged
        """,
        ctx.fp,
    ).fetchone()
    return {
        "military":    row["military"]    or 0,
        "interesting": row["interesting"] or 0,
        "anonymous":   row["anonymous"]   or 0,
    }


def _stats_top_airlines(conn, ctx: _StatsCtx) -> list[dict]:
    rows = conn.execute(
        f"""
        SELECT
            substr(f.callsign,1,3)      AS airline,
            al.name                     AS airline_name,
            COUNT(*)                    AS flights,
            COUNT(DISTINCT f.icao_hex)  AS unique_aircraft
        FROM flights f
        LEFT JOIN airlines al ON al.icao_code = substr(f.callsign,1,3)
        WHERE f.callsign IS NOT NULL AND length(f.callsign) >= 3 {ctx.fjwa}
        GROUP BY airline
        ORDER BY flights DESC, airline
        LIMIT 20
        """,
        ctx.fp,
    ).fetchall()
    return [dict(r) for r in rows]


def _stats_top_aircraft_types(conn, ctx: _StatsCtx) -> list[dict]:
    # PY-2 (Audit 2026-05-31): include adsbx_overrides so types known only via
    # adsbx still appear and match /api/flights. flight-row → aircraft_db →
    # adsbx_overrides priority mirrors _ENRICH_TYPE used everywhere else.
    # A2611-R15: GROUP BY type, so type_desc must be an aggregate over the
    # PAIRED per-row descriptions (a bare column would take an arbitrary row,
    # possibly a mismatched airframe).  aircraft_db is preferred over
    # adsbx_overrides group-wide (their casings differ: plain MAX over the
    # COALESCEd desc would flip to the override's casing); '' if none pairs.
    rows = conn.execute(
        f"""
        WITH per_aircraft AS MATERIALIZED (
            SELECT icao_hex, aircraft_type, COUNT(*) AS flights
            FROM flights {ctx.fw}
            GROUP BY icao_hex, aircraft_type
        )
        SELECT
            {_deps._ENRICH_TYPE}  AS type,
            COALESCE(MAX({_deps._ENRICH_DESC_ADB}),
                     MAX({_deps._ENRICH_DESC_AXO}), '')  AS type_desc,
            SUM(f.flights)        AS flights,
            COUNT(DISTINCT f.icao_hex) AS unique_aircraft
        FROM per_aircraft f {_deps._ENRICH_JOIN}
        WHERE {_deps._ENRICH_TYPE} IS NOT NULL
        GROUP BY type
        ORDER BY flights DESC, type
        LIMIT 20
        """,
        ctx.fp,
    ).fetchall()
    return [dict(r) for r in rows]


def _stats_top_routes(conn, ctx: _StatsCtx) -> list[dict]:
    rows = conn.execute(
        f"""
        SELECT cr.origin_icao,
               cr.dest_icao,
               ap_o.name   AS origin_name,
               ap_d.name   AS dest_name,
               COUNT(*)    AS flights
        FROM flights f
        JOIN callsign_routes cr ON cr.callsign = f.callsign
        LEFT JOIN airports ap_o ON ap_o.icao_code = cr.origin_icao
        LEFT JOIN airports ap_d ON ap_d.icao_code = cr.dest_icao
        WHERE cr.origin_icao IS NOT NULL AND cr.dest_icao IS NOT NULL {ctx.fjwa}
        GROUP BY cr.origin_icao, cr.dest_icao
        ORDER BY flights DESC, cr.origin_icao, cr.dest_icao
        LIMIT 20
        """,
        ctx.fp,
    ).fetchall()
    return [dict(r) for r in rows]


def _stats_top_airports(conn, ctx: _StatsCtx) -> list[dict]:
    rows = conn.execute(
        f"""
        SELECT icao_code, name, country, SUM(cnt) AS appearances
        FROM (
            SELECT ap_o.icao_code, ap_o.name, ap_o.country, COUNT(*) AS cnt
            FROM flights f
            JOIN callsign_routes cr ON cr.callsign = f.callsign
            JOIN airports ap_o ON ap_o.icao_code = cr.origin_icao
            WHERE cr.origin_icao IS NOT NULL {ctx.fjwa}
            GROUP BY ap_o.icao_code
            UNION ALL
            SELECT ap_d.icao_code, ap_d.name, ap_d.country, COUNT(*) AS cnt
            FROM flights f
            JOIN callsign_routes cr ON cr.callsign = f.callsign
            JOIN airports ap_d ON ap_d.icao_code = cr.dest_icao
            WHERE cr.dest_icao IS NOT NULL {ctx.fjwa}
            GROUP BY ap_d.icao_code
        )
        GROUP BY icao_code
        ORDER BY appearances DESC, icao_code
        LIMIT 20
        """,
        ctx.fp + ctx.fp,
    ).fetchall()
    return [dict(r) for r in rows]


def _stats_hourly_distribution(conn, ctx: _StatsCtx) -> list[dict]:
    rows = conn.execute(
        f"""
        SELECT CAST(strftime('%H', first_seen, 'unixepoch', 'localtime') AS INTEGER) AS hour,
               COUNT(*) AS count
        FROM flights {ctx.fw}
        GROUP BY hour
        ORDER BY hour
        """,
        ctx.fp,
    ).fetchall()
    hourly_map = {r["hour"]: r["count"] for r in rows}
    return [{"hour": h, "count": hourly_map.get(h, 0)} for h in range(24)]


def _stats_daily_unique(conn, ctx: _StatsCtx) -> list[dict]:
    if not ctx.filtered:
        rows = conn.execute(
            """
            SELECT * FROM (
                SELECT date(first_seen, 'unixepoch', 'localtime') AS day,
                       COUNT(DISTINCT icao_hex) AS unique_aircraft,
                       COUNT(*) AS flights,
                       SUM(total_positions) AS positions
                FROM flights
                WHERE first_seen > ?
                GROUP BY day
                ORDER BY day DESC
                LIMIT 31
            ) ORDER BY day ASC
            """,
            # Keep the NEWEST 31 local dates, then re-sort ascending. cutoff_30d
            # is `now - 30*86400` (an instant, not a day boundary), so the WHERE
            # straddles 31 local dates (partial start day + 30 full days). Across
            # spring-forward the window is 721 wall-clock hours and can span 32
            # dates; ASC + LIMIT would then drop today's bar.
            (ctx.cutoff_30d,),
        ).fetchall()
    else:
        rows = conn.execute(
            f"""
            SELECT date(first_seen, 'unixepoch', 'localtime') AS day,
                   COUNT(DISTINCT icao_hex) AS unique_aircraft,
                   COUNT(*) AS flights,
                   SUM(total_positions) AS positions
            FROM flights
            {ctx.fw}
            GROUP BY day
            ORDER BY day ASC
            """,
            ctx.fp,
        ).fetchall()
    return [dict(r) for r in rows]


def _stats_new_aircraft(conn, ctx: _StatsCtx) -> dict:
    if not ctx.filtered:
        new_having  = "HAVING MIN(f.first_seen) > ?"
        new_cnt_sql = "SELECT COUNT(*) FROM (SELECT icao_hex FROM flights GROUP BY icao_hex HAVING MIN(first_seen) > ?)"
        new_params  = (ctx.cutoff_24h,)
    else:
        # BE-16: half-open [ts_lo, ts_hi) to match the rest of the stats range.
        new_having  = "HAVING MIN(f.first_seen) >= ? AND MIN(f.first_seen) < ?"
        new_cnt_sql = "SELECT COUNT(*) FROM (SELECT icao_hex FROM flights GROUP BY icao_hex HAVING MIN(first_seen) >= ? AND MIN(first_seen) < ?)"
        new_params  = (ctx.ts_lo, ctx.ts_hi)

    rows = conn.execute(
        f"""
        SELECT sub.icao_hex,
               COALESCE(f2.registration, adb.registration, axo.registration) AS registration,
               COALESCE(f2.aircraft_type, adb.type_code, axo.type_code)     AS aircraft_type,
               {_deps._enrich_desc("f2")}                                   AS type_desc,
               {_deps._FLAGS_EXPR_SUB}                                      AS flags,
               sub.first_seen_ever
        FROM (
            SELECT f.icao_hex, MIN(f.first_seen) AS first_seen_ever
            FROM flights f
            GROUP BY f.icao_hex
            {new_having}
            ORDER BY MIN(f.first_seen) DESC, f.icao_hex
            LIMIT 10
        ) sub
        -- BE-15 (Audit 2026-05-31): two flights for one ICAO can share the
        -- exact first_seen, so an equality self-join would match both and emit
        -- a duplicate row with a non-deterministic reg/type.  Resolve to a
        -- single representative (highest id among the earliest-first_seen
        -- flights) via a correlated pick.
        LEFT JOIN flights f2 ON f2.id = (
            SELECT f3.id FROM flights f3
            WHERE f3.icao_hex = sub.icao_hex
              AND f3.first_seen = sub.first_seen_ever
            ORDER BY f3.id DESC LIMIT 1
        )
        LEFT JOIN aircraft_db     adb ON adb.icao_hex = sub.icao_hex
        LEFT JOIN adsbx_overrides axo ON axo.icao_hex = sub.icao_hex
        ORDER BY sub.first_seen_ever DESC, sub.icao_hex
        """,
        new_params,
    ).fetchall()
    total = conn.execute(new_cnt_sql, new_params).fetchone()[0] or 0
    return {"total": total, "items": [dict(r) for r in rows]}


def _stats_frequent_aircraft(conn, ctx: _StatsCtx) -> list[dict]:
    # registration / aircraft_type next to the single MAX() come from the row
    # that holds the maximum, i.e. the aircraft's latest flight.
    rows = conn.execute(
        f"""
        WITH top AS MATERIALIZED (
            SELECT icao_hex, registration, aircraft_type,
                   COUNT(*)       AS flights,
                   MAX(last_seen) AS last_seen
            FROM flights {ctx.fw}
            GROUP BY icao_hex
            ORDER BY flights DESC, icao_hex
            LIMIT 15
        )
        SELECT f.icao_hex,
               {_deps._ENRICH_REG}   AS registration,
               {_deps._ENRICH_TYPE}  AS aircraft_type,
               {_deps._ENRICH_DESC}  AS type_desc,
               {_deps._FLAGS_EXPR_F} AS flags,
               f.flights,
               f.last_seen
        FROM top f {_deps._ENRICH_JOIN}
        ORDER BY f.flights DESC, f.icao_hex
        """,
        ctx.fp,
    ).fetchall()
    return [dict(r) for r in rows]


def _stats_top_countries(conn, ctx: _StatsCtx) -> list[dict]:
    # Aggregated entirely in SQL via the pre-built CASE expression.
    return [dict(r) for r in conn.execute(
        f"""
        WITH per_aircraft AS MATERIALIZED (
            SELECT icao_hex, COUNT(*) AS n
            FROM flights {ctx.fw}
            GROUP BY icao_hex
        )
        SELECT {icao_ranges.COUNTRY_SQL_CASE} AS country,
               SUM(n)                          AS flights,
               COUNT(*)                        AS unique_aircraft
        FROM per_aircraft
        GROUP BY country
        ORDER BY flights DESC, country
        LIMIT 15
        """,
        ctx.fp,
    ).fetchall()]


def _stats_heatmap(conn, ctx: _StatsCtx) -> list[dict]:
    rows = conn.execute(
        f"""
        SELECT CAST(strftime('%w', first_seen, 'unixepoch', 'localtime') AS INT) AS dow,
               CAST(strftime('%H', first_seen, 'unixepoch', 'localtime') AS INT) AS hour,
               COUNT(*) AS count
        FROM flights {ctx.fw}
        GROUP BY dow, hour
        ORDER BY dow, hour
        """,
        ctx.fp,
    ).fetchall()
    return [dict(r) for r in rows]


def _stats_furthest(conn, ctx: _StatsCtx) -> dict | None:
    # Sprint 1 #4: surface the record-set timestamp under `record_set_at` so the
    # frontend MaxRangeCard sublabel can render `{callsign} · set {date}`.
    row = conn.execute(
        f"""
        SELECT {_deps._FLIGHT_COLS}
        FROM flights f {_deps._FLIGHT_JOIN}
        WHERE f.max_distance_nm IS NOT NULL {ctx.fjwa}
        ORDER BY f.max_distance_nm DESC, f.id
        LIMIT 1
        """,
        ctx.fp,
    ).fetchone()
    if not row:
        return None
    furthest = dict(row)
    # Rename, don't duplicate: keep a single timestamp key so a future cleanup of
    # `first_seen` from the projection doesn't leave a stale alias behind.
    furthest["record_set_at"] = furthest.pop("first_seen", None)
    return furthest


def _compute_stats_sync(from_ts: int | None, to_ts: int | None) -> dict:
    """Build the full ``/api/stats`` payload (every sub-query).

    Extracted from ``api_stats`` so the cache prewarmer can warm the all-time
    payload (``from_ts=to_ts=None``) on a background thread. Pure reads plus
    ``os.path.getsize`` — never writes ``history.db``; only the caller mutates
    the in-memory response cache.

    Structure: the tightly-coupled aggregation core (filter setup, main `agg`/
    `live` queries, percentages, previous-window, lifetime) stays inline here;
    each independent tail section is a ``_stats_*`` helper above, fed a
    ``_StatsCtx``.

    The unfiltered (all-time) payload embeds ``now``-relative fields
    (``flights_last_24h``, ``trends``, the 24 h new-aircraft cutoff) computed at
    call time; when served from the prewarmed cache they reflect warm time
    (up to ~1 h stale at the prewarm cadence). Acceptable — all-time is an
    opt-in lifetime view and the page defaults to 7d.
    """
    filtered = from_ts is not None or to_ts is not None
    conn = _deps.db()
    now = int(time.time())
    cutoff_24h      = now - 86400
    cutoff_7d       = now - 7 * 86400
    cutoff_30d      = now - 30 * 86400
    cutoff_prev_24h = now - 2 * 86400
    cutoff_prev_7d  = now - 14 * 86400

    # WHERE fragments injected into all range-aware queries. BE-16: built from
    # the shared half-open _build_date_filter so stats match history/export
    # ([from, to) — a flight at exactly `to` is excluded).
    if filtered:
        ts_lo = from_ts if from_ts is not None else 0
        ts_hi = to_ts   if to_ts   is not None else now
        _dc,  _fp_list = _deps._build_date_filter(ts_lo, ts_hi, col="first_seen")
        _djc, _        = _deps._build_date_filter(ts_lo, ts_hi, col="f.first_seen")
        _dsql  = " AND ".join(_dc)    # first_seen >= ? AND first_seen < ?
        _djsql = " AND ".join(_djc)   # f.first_seen >= ? AND f.first_seen < ?
        _fw   = "WHERE " + _dsql      # standalone, unaliased
        _fjw  = "WHERE " + _djsql     # standalone, aliased table
        _fjwa = "AND "   + _djsql     # appended to existing WHERE, aliased table
        _fp   = tuple(_fp_list)
    else:
        ts_lo = 0
        ts_hi = now
        _fw = _fjw = _fjwa = ""
        _fp = ()

    # --- Main aggregation (coupled core — stays inline) ---
    if not filtered:
        # Single pass: shared columns + the relative-window CASE WHENs.
        agg = conn.execute(
            f"SELECT {_STATS_AGG_COLS}, {_STATS_REL_COLS} FROM flights",
            (cutoff_24h, cutoff_7d, cutoff_prev_24h, cutoff_24h, cutoff_prev_7d, cutoff_7d),
        ).fetchone()
        flights_24h      = agg["flights_24h"]
        flights_7d       = agg["flights_7d"]
        flights_prev_24h = agg["flights_prev_24h"] or 0
        flights_prev_7d  = agg["flights_prev_7d"]  or 0
    else:
        # Filtered: agg over selected range; live window stats from separate query.
        agg = conn.execute(
            f"SELECT {_STATS_AGG_COLS} FROM flights {_fw}",
            _fp,
        ).fetchone()
        live = conn.execute(
            """
            SELECT
                -- Audit 2026-06-01 S: half-open [lo, hi) — see _STATS_REL_COLS.
                SUM(CASE WHEN first_seen >= ? THEN 1 ELSE 0 END)                     AS flights_24h,
                SUM(CASE WHEN first_seen >= ? THEN 1 ELSE 0 END)                     AS flights_7d,
                SUM(CASE WHEN first_seen >= ? AND first_seen < ? THEN 1 ELSE 0 END) AS flights_prev_24h,
                SUM(CASE WHEN first_seen >= ? AND first_seen < ? THEN 1 ELSE 0 END) AS flights_prev_7d
            FROM flights
            WHERE first_seen >= ?
            """,
            (cutoff_24h, cutoff_7d, cutoff_prev_24h, cutoff_24h, cutoff_prev_7d, cutoff_7d,
             cutoff_prev_7d),
        ).fetchone()
        flights_24h      = live["flights_24h"]      or 0
        flights_7d       = live["flights_7d"]       or 0
        flights_prev_24h = live["flights_prev_24h"] or 0
        flights_prev_7d  = live["flights_prev_7d"]  or 0

    adsb_pct  = agg["adsb_pct"]  or 0
    mlat_pct  = agg["mlat_pct"]  or 0
    # clamp: adsb_pct/mlat_pct are each independently ROUND(…,1), so their sum
    # can exceed 100 → a tiny negative "other" slice without the floor.
    other_pct = max(0.0, round(100.0 - adsb_pct - mlat_pct, 1))

    # Previous-window deltas. Frontend KPI cards have a `prev` slot that was
    # previously only fed by `trends.flights_*_prev` (24h/7d only), leaving every
    # other range with empty em-dashes. Compute totals over `[ts_lo - D, ts_lo)`
    # where D = current window length so Flights / Unique aircraft / Position
    # fixes all show a real comparison. Skipped for unfiltered (no prior window).
    previous_window: dict | None = None
    if filtered:
        window_seconds = ts_hi - ts_lo
        if window_seconds > 0:
            prev_lo = ts_lo - window_seconds
            prev_hi = ts_lo
            # Half-open `[prev_lo, prev_hi)` (BE-16): the upper bound is exclusive
            # so a flight whose first_seen lands on the boundary second `ts_lo`
            # belongs to the current window only, never to both.
            prev_agg = conn.execute(
                """
                SELECT
                    COUNT(*)                  AS total_flights,
                    SUM(total_positions)      AS total_positions,
                    COUNT(DISTINCT icao_hex)  AS unique_aircraft
                FROM flights
                WHERE first_seen >= ? AND first_seen < ?
                """,
                (prev_lo, prev_hi),
            ).fetchone()
            previous_window = {
                "from_ts":         prev_lo,
                "to_ts":           prev_hi,
                "total_flights":   prev_agg["total_flights"] or 0,
                "total_positions": prev_agg["total_positions"] or 0,
                "unique_aircraft": prev_agg["unique_aircraft"] or 0,
            }

    try:
        db_size = os.path.getsize(config.DB_PATH)
    except OSError:
        db_size = None

    # Lifetime block — receiver-wide totals NOT scoped to the selected window
    # (the "About this receiver" footer reads these so they stay stable across
    # range changes). All-time: the main `agg`. A range: the cached all-time
    # payload (A2612-78, at most as old as its TTL), else an extra aggregation.
    cached_all = cache._get_cache("stats") if filtered else None
    if cached_all is not None:
        lifetime = {**cached_all["lifetime"], "db_size_bytes": db_size}
    else:
        life = agg if not filtered else conn.execute(
            f"SELECT {_STATS_AGG_COLS} FROM flights").fetchone()
        life_adsb, life_mlat = life["adsb_pct"] or 0, life["mlat_pct"] or 0
        lifetime = {
            "total_flights":    life["total_flights"],
            # SUM() returns NULL on an empty `flights` table; the StatsResponse
            # TS interface declares this as `number` (not nullable).
            "total_positions":  life["total_positions"] or 0,
            "unique_aircraft":  life["unique_aircraft"],
            "unique_airlines":  life["unique_airlines"],
            "oldest_flight":    life["oldest_flight"],
            "db_size_bytes":    db_size,
            "source_breakdown": {
                "adsb":  life_adsb,
                "mlat":  life_mlat,
                "other": max(0.0, round(100.0 - life_adsb - life_mlat, 1)),
            },
        }

    # --- Independent tail sections (each its own helper) ---
    ctx = _StatsCtx(
        filtered=filtered, fw=_fw, fjw=_fjw, fjwa=_fjwa, fp=_fp,
        ts_lo=ts_lo, ts_hi=ts_hi, cutoff_24h=cutoff_24h, cutoff_30d=cutoff_30d,
    )
    flags = _stats_flags(conn, ctx)

    result = {
        "total_flights":           agg["total_flights"],
        "total_positions":         agg["total_positions"],
        "unique_aircraft":         agg["unique_aircraft"],
        "unique_airlines":         agg["unique_airlines"],
        "db_size_bytes":           db_size,
        "oldest_flight":           agg["oldest_flight"],
        "flights_last_24h":        flights_24h,
        "flights_last_7d":         flights_7d,
        "source_breakdown":        {"adsb": adsb_pct, "mlat": mlat_pct, "other": other_pct},
        "top_airlines":            _stats_top_airlines(conn, ctx),
        "top_aircraft_types":      _stats_top_aircraft_types(conn, ctx),
        "hourly_distribution":     _stats_hourly_distribution(conn, ctx),
        "daily_unique_aircraft":   _stats_daily_unique(conn, ctx),
        "altitude_distribution":   [
            {"band": "Ground / <1k", "count": agg["alt_0_1k"]   or 0},
            {"band": "1k–5k",        "count": agg["alt_1k_5k"]  or 0},
            {"band": "5k–10k",       "count": agg["alt_5k_10k"] or 0},
            {"band": "10k–20k",      "count": agg["alt_10k_20k"] or 0},
            {"band": "20k–30k",      "count": agg["alt_20k_30k"] or 0},
            {"band": "30k–40k",      "count": agg["alt_30k_40k"] or 0},
            {"band": "40k+",         "count": agg["alt_40k_plus"] or 0},
        ],
        "military_flights":        flags["military"],
        "interesting_flights":     flags["interesting"],
        "anonymous_flights":       flags["anonymous"],
        "squawk_counts":           {
            "7700": agg["squawk_7700"] or 0,
            "7600": agg["squawk_7600"] or 0,
            "7500": agg["squawk_7500"] or 0,
        },
        "new_aircraft":            _stats_new_aircraft(conn, ctx),
        "furthest_aircraft":       _stats_furthest(conn, ctx),
        "receiver_lat":            config.RECEIVER_LAT,
        "receiver_lon":            config.RECEIVER_LON,
        "trends": {
            "flights_24h_prev": flights_prev_24h,
            "flights_7d_prev":  flights_prev_7d,
        },
        "previous_window": previous_window,
        "lifetime": lifetime,
        "heatmap": _stats_heatmap(conn, ctx),
        "top_countries": _stats_top_countries(conn, ctx),
        "frequent_aircraft": _stats_frequent_aircraft(conn, ctx),
        "top_routes":   _stats_top_routes(conn, ctx),
        "top_airports": _stats_top_airports(conn, ctx),
        "range":  {"from": from_ts, "to": to_ts} if filtered else None,
    }
    return result


@router.get("/api/stats/records")
def api_stats_records() -> dict:
    """All-time personal records: furthest / fastest / highest / longest flight."""
    cached = cache._get_cache("records")
    if cached is not None:
        return cached

    conn = _deps.db()

    # Audit-13 A13-040: previously accepted any string as `order_col` and
    # f-stringed it into SQL — latent SQLi if a future caller forwarded a
    # query param. Explicit allowlist enforced at function entry via
    # _deps._assert_top1_column.
    def _top1(order_col: str, extra_where: str = "", extra_params: tuple = ()) -> dict | None:
        _deps._assert_top1_column(order_col)
        row = conn.execute(
            f"""
            SELECT {_deps._FLIGHT_COLS}
            FROM flights f {_deps._FLIGHT_JOIN}
            WHERE f.{order_col} IS NOT NULL {extra_where}
            ORDER BY f.{order_col} DESC
            LIMIT 1
            """,
            extra_params,
        ).fetchone()
        return dict(row) if row else None

    furthest = _top1("max_distance_nm")
    # Audit-13 A13-050: parameterise MAX_GS_* numerics (previously f-stringed).
    fastest  = _top1(
        "max_gs",
        "AND f.max_gs <= CASE WHEN (COALESCE(adb.flags, 0) | COALESCE(axo.flags, 0)) "
        f"& {config.FLAG_MILITARY} != 0"
        " THEN ? ELSE ? END",
        (config.MAX_GS_MILITARY_KTS, config.MAX_GS_CIVIL_KTS),
    )
    highest  = _top1("max_alt_baro")

    longest_row = conn.execute(
        f"""
        SELECT {_deps._FLIGHT_COLS}, (f.last_seen - f.first_seen) AS duration_s
        FROM flights f {_deps._FLIGHT_JOIN}
        WHERE f.last_seen > f.first_seen
        ORDER BY duration_s DESC
        LIMIT 1
        """
    ).fetchone()
    longest = dict(longest_row) if longest_row else None

    result = {
        "furthest": furthest,
        "fastest":  fastest,
        "highest":  highest,
        "longest":  longest,
    }
    cache._set_cache("records", result)
    return result


@router.get("/api/stats/polar")
def api_stats_polar() -> dict:
    """Max detection range per 10° azimuth bucket (36 buckets, 0 = North)."""
    cached = cache._get_cache("polar")
    if cached is not None:
        return cached

    # BUCKET_DEG controls angular resolution of the polar plot.
    # 10° (36 buckets) is a good default.
    BUCKET_DEG = 10
    n_buckets = 360 // BUCKET_DEG

    # Use precomputed max_distance_bearing from flights table (much faster
    # than scanning millions of position rows with trig math).
    sql_rows = _deps.db().execute(
        f"""
        SELECT
            CAST(max_distance_bearing / {BUCKET_DEG} AS INT) AS bucket,
            MAX(max_distance_nm) AS max_dist_nm
        FROM flights
        WHERE max_distance_nm IS NOT NULL AND max_distance_bearing IS NOT NULL
        GROUP BY bucket
        """
    ).fetchall()

    buckets: list[float] = [0.0] * n_buckets
    for r in sql_rows:
        if r["bucket"] is not None:
            buckets[int(r["bucket"]) % n_buckets] = r["max_dist_nm"] or 0.0

    result = {
        "buckets": [
            {"bearing": i * BUCKET_DEG, "max_dist_nm": round(buckets[i], 1)}
            for i in range(n_buckets)
        ]
    }
    cache._set_cache("polar", result)
    return result
