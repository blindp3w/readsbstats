"""Aircraft drill-down, flagged gallery, airline/type flights, and aircraft-level photo."""

from __future__ import annotations

from fastapi import APIRouter, Query

from .. import cache, config, icao_ranges, photo_sources, schemas
from . import _deps, _photos


router = APIRouter()

# Query-time anonymous bit for the single-hex identity lookup (never stored).
_ANON_SQL_BASE = icao_ranges.anonymous_flag_sql("base.h", config.FLAG_ANONYMOUS)

# A2611-16: one aircraft's identity follows the same precedence as the flight
# list (_deps._ENRICH_REG / _ENRICH_TYPE / _FLAGS_EXPR_F): the latest flight row
# carrying a value, then aircraft_db, then adsbx_overrides; flags OR-merge both
# tables plus the query-time anonymous bit.
# A2611-R12b: type_desc is paired with the CHOSEN type_code (a description of
# another type must never ride along): the matching aircraft_db / override
# description, else any aircraft_db description of that code
# (idx_aircraft_db_type_code), else NULL.  ``IS`` (not ``=``) so an airframe with
# no type anywhere keeps an aircraft_db description that has no code.  The
# list-wide ``_deps._ENRICH_DESC`` is paired too (A2611-R15) but without the
# any-aircraft_db-row fallback (per-row cost).
_IDENTITY_SQL = f"""
    SELECT
        COALESCE(
            (SELECT registration FROM flights
              WHERE icao_hex = base.h AND registration IS NOT NULL
              ORDER BY first_seen DESC LIMIT 1),
            base.adb_reg, base.axo_reg)                         AS registration,
        base.tc                                                 AS type_code,
        COALESCE(
            CASE WHEN base.adb_tc IS base.tc THEN base.adb_td END,
            CASE WHEN base.axo_tc IS base.tc THEN base.axo_td END,
            (SELECT type_desc FROM aircraft_db
              WHERE type_code = base.tc AND type_desc IS NOT NULL
              LIMIT 1))                                         AS type_desc,
        (COALESCE(base.adb_flags, 0) | COALESCE(base.axo_flags, 0)
         | {_ANON_SQL_BASE})                                    AS flags,
        base.known                                              AS known
    FROM (
        SELECT b.h AS h,
               (EXISTS (SELECT 1 FROM flights WHERE icao_hex = b.h)
                OR axo.icao_hex IS NOT NULL)                    AS known,
               adb.registration AS adb_reg, adb.type_code AS adb_tc,
               adb.type_desc AS adb_td, adb.flags AS adb_flags,
               axo.registration AS axo_reg, axo.type_code AS axo_tc,
               axo.type_desc AS axo_td, axo.flags AS axo_flags,
               COALESCE(
                   (SELECT aircraft_type FROM flights
                     WHERE icao_hex = b.h AND aircraft_type IS NOT NULL
                     ORDER BY first_seen DESC LIMIT 1),
                   adb.type_code, axo.type_code)                AS tc
        FROM (SELECT ? AS h) b
        LEFT JOIN aircraft_db     adb ON adb.icao_hex = b.h
        LEFT JOIN adsbx_overrides axo ON axo.icao_hex = b.h
    ) base
"""


def _aircraft_identity_known(conn, icao: str) -> tuple[dict, bool]:
    """(identity, known) for one ICAO hex in a single query.

    ``known`` (A2612-01) is true when this receiver has seen the aircraft: a
    ``flights`` row or an ``adsbx_overrides`` row (the ADSBx poller only stores
    aircraft near the receiver). An ``aircraft_db`` row proves nothing: that
    table lists the airframes of the whole world (A2612-76).
    The identity SELECT never returns no row (it LEFT JOINs a one-row
    subquery), so "unknown" must be an explicit flag, not an empty dict.
    """
    row = conn.execute(_IDENTITY_SQL, (icao,)).fetchone()
    if not row:
        return {}, False
    d = dict(row)
    return d, bool(d.pop("known"))


def _aircraft_identity(conn, icao: str) -> dict:
    """registration / type_code / type_desc / flags for one ICAO hex."""
    return _aircraft_identity_known(conn, icao)[0]


@router.get("/api/aircraft/{icao_hex}/flights")
def api_aircraft_flights(
    icao_hex: str,
    limit: int = Query(config.DEFAULT_PAGE_SIZE, ge=1, le=config.MAX_PAGE_SIZE),
    offset: int = Query(0, ge=0, le=500_000),
    sort_by: str | None = Query(None),
    sort_dir: str | None = Query(None, description="asc | desc"),
) -> dict:
    # BUG-9: an unknown / never-seen (but well-formed) ICAO returns HTTP 200
    # with a sparse all-NULL `aircraft_info` and `total == 0` / empty `flights`,
    # NOT a 404. This is the intentional contract: the SPA drill-down renders the
    # empty state from the 200 body, and a malformed ICAO is already rejected as
    # 404 upstream by `_parse_icao_path`. Changing this to 404 would require
    # coordinated SPA work (the page would need to handle a 404 it currently
    # never expects), so it is deliberately left as 200.
    conn = _deps.db()
    icao = _deps._parse_icao_path(icao_hex)

    # Single query for count + aggregates (avoids two full scans)
    aggs_row = conn.execute(
        """
        SELECT COUNT(*)                    AS total_flights,
               MIN(first_seen)             AS first_seen,
               MAX(last_seen)              AS last_seen,
               SUM(last_seen - first_seen) AS total_duration_sec
        FROM flights WHERE icao_hex = ?
        """,
        (icao,),
    ).fetchone()
    total = aggs_row["total_flights"] if aggs_row else 0

    order_col = _deps._SORT_COLS.get(sort_by or "first_seen", "f.first_seen")
    order_dir = "ASC" if (sort_dir or "").lower() == "asc" else "DESC"

    rows = conn.execute(
        f"""
        SELECT {_deps._FLIGHT_COLS}
        FROM flights f {_deps._FLIGHT_JOIN}
        WHERE f.icao_hex = ?
        ORDER BY {order_col} {order_dir}
        LIMIT ? OFFSET ?
        """,
        (icao, limit, offset),
    ).fetchall()

    aircraft_info = {**_aircraft_identity(conn, icao), **(dict(aggs_row) if aggs_row else {})}
    aircraft_info["country"] = icao_ranges.icao_to_country(icao)

    return {"total": total, "icao_hex": icao, "aircraft_info": aircraft_info,
            "flights": [dict(r) for r in rows]}


@router.get("/api/aircraft/flagged")
def api_aircraft_flagged(
    flags: str | None = Query(None, description="military | interesting | anonymous"),
    limit: int = Query(config.DEFAULT_PAGE_SIZE, ge=1, le=config.MAX_PAGE_SIZE),
    offset: int = Query(0, ge=0, le=500_000),
    sort_by: str | None = Query(None),
    sort_dir: str | None = Query(None, description="asc | desc"),
) -> dict:
    # Audit 17: this is the heaviest read handler (an index-unfriendly flag
    # bitmask over two LEFT JOINs). Cache by the full query shape so a gallery
    # view/sort doesn't re-scan on every request. Short TTL keeps it fresh as
    # new flights/photos/override flags land.
    #
    # A2612-12: the key is built from the RESOLVED branch / column / direction,
    # not the raw query strings -- ``?sort_by=junk``, ``?sort_dir=ASC`` vs
    # ``asc`` or ``?flags=junk`` all resolve to an existing shape and must share
    # its entry (otherwise a client can mint unlimited distinct keys for the same
    # heavy scan and evict the cache). The cold compute is single-flight, like
    # /api/stats, so a burst of identical cold requests scans once.
    flag_branch = flags if flags in ("military", "interesting", "anonymous") else "all"
    # Audit-13 A13-077: shared allowlist at module top so this endpoint
    # follows the same pattern as /api/flights — no inline ad-hoc maps.
    order_col = _deps._FLAGGED_SORT_COLS.get(sort_by or "last_seen", "last_seen")
    order_dir = "ASC" if (sort_dir or "").lower() == "asc" else "DESC"

    cache_key = f"flagged:{flag_branch}:{order_col}:{order_dir}:{limit}:{offset}"
    cached = cache._get_cache(cache_key)
    if cached is not None:
        return cached
    with _deps.heavy_request(cache._flagged_compute_lock):
        cached = cache._get_cache(cache_key)
        if cached is not None:
            return cached
        result = _compute_flagged(flag_branch, order_col, order_dir, limit, offset)
        cache._set_cache(cache_key, result)
        return result


def _compute_flagged(flag_branch: str, order_col: str, order_dir: str,
                     limit: int, offset: int) -> dict:
    """Run the flagged-gallery query. ``flag_branch`` / ``order_col`` /
    ``order_dir`` are already resolved against their allowlists by the caller."""
    conn = _deps.db()

    _MIL, _INT, _ANON = config.FLAG_MILITARY, config.FLAG_INTERESTING, config.FLAG_ANONYMOUS
    if flag_branch == "military":
        flag_filter = f"flags & {_MIL}"
    elif flag_branch == "interesting":
        flag_filter = f"flags & {_INT} AND NOT flags & {_MIL}"
    elif flag_branch == "anonymous":
        # Same precedence rule as the history filter — surface anon-only here.
        flag_filter = f"flags & {_ANON} AND NOT flags & {_MIL | _INT}"
    else:
        # Default "all" tab: military | interesting | anonymous
        flag_filter = f"flags & {_MIL | _INT | _ANON}"

    # A2612-57: the flags depend only on the aircraft, and their SQL is slow (an
    # ICAO-range CASE of several KB), so it runs once per aircraft, not once per
    # flight. MATERIALIZED keeps SQLite from folding `seen` into `hit`; CROSS
    # JOIN makes it read only the hits' flights, through idx_flights_icao_first.
    hit_ctes = f"""
        seen AS MATERIALIZED (SELECT DISTINCT icao_hex FROM flights),
        flagged AS MATERIALIZED (
            SELECT f.icao_hex, {_deps._FLAGS_EXPR_F} AS flags
            FROM seen f {_deps._ENRICH_JOIN}
        ),
        hit AS MATERIALIZED (SELECT icao_hex, flags FROM flagged WHERE {flag_filter})
    """

    # BE-15 (Audit 2026-05-31): `latest` picks one deterministic representative
    # flight per ICAO (latest by last_seen, id as tiebreak) and carries the
    # aircraft's COUNT/MIN/MAX. `COUNT(*) OVER ()` gives the pre-LIMIT total.
    rows = conn.execute(
        f"""
        WITH {hit_ctes},
        latest AS (
            SELECT * FROM (
                SELECT
                    h.flags, f.icao_hex, f.registration, f.aircraft_type,
                    ROW_NUMBER() OVER (PARTITION BY f.icao_hex
                                       ORDER BY f.last_seen DESC, f.id DESC) AS rn,
                    COUNT(*)          OVER per_aircraft AS flight_count,
                    MIN(f.first_seen) OVER per_aircraft AS first_seen,
                    MAX(f.last_seen)  OVER per_aircraft AS last_seen
                FROM hit h CROSS JOIN flights f ON f.icao_hex = h.icao_hex
                WINDOW per_aircraft AS (PARTITION BY f.icao_hex)
            ) WHERE rn = 1
        ),
        card AS (
            SELECT
                f.icao_hex,
                {_deps._ENRICH_REG}  AS registration,
                {_deps._ENRICH_TYPE} AS aircraft_type,
                {_deps._ENRICH_DESC} AS type_desc,
                f.flags, f.flight_count, f.first_seen, f.last_seen
            FROM latest f {_deps._ENRICH_JOIN}
        )
        SELECT
            c.*,
            COUNT(*) OVER ()                                                AS total_count,
            COALESCE(p.thumbnail_url, tp.thumbnail_url)                     AS thumbnail_url,
            COALESCE(p.large_url,     tp.large_url)                         AS large_url,
            COALESCE(p.link_url,      tp.link_url)                          AS link_url,
            COALESCE(p.photographer,  tp.photographer)                      AS photographer,
            CASE WHEN p.thumbnail_url IS NULL AND tp.thumbnail_url IS NOT NULL
                 THEN 1 ELSE 0 END                                          AS is_type_photo
        FROM card c
        LEFT JOIN photos p      ON p.icao_hex  = c.icao_hex
        -- Type-photo fallback for the type the card shows (A2611-R15; same
        -- type as the aircraft page's photo), not the aircraft_db type.
        LEFT JOIN type_photos tp ON tp.type_code = c.aircraft_type
        ORDER BY {order_col} {order_dir}, c.icao_hex
        LIMIT ? OFFSET ?
        """,
        (limit, offset),
    ).fetchall()

    if rows:
        total = rows[0]["total_count"]
    elif offset == 0:
        total = 0
    else:
        # Beyond-end page: the window total is unavailable (no rows). Fall back
        # to a single cheap count so pagination still reports the real total.
        total = conn.execute(
            f"WITH {hit_ctes} SELECT COUNT(*) AS cnt FROM hit"
        ).fetchone()["cnt"]

    aircraft = []
    for r in rows:
        d = dict(r)
        d.pop("total_count", None)
        d["is_type_photo"] = bool(d["is_type_photo"])
        d["country"] = icao_ranges.icao_to_country(d["icao_hex"])
        # PY-6 (Audit 2026-05-31): the photo columns come straight from
        # `photos` / `type_photos` (no per-source allowlist gate at SELECT
        # time). Apply the API-boundary suppression so off-allowlist
        # cached URLs don't reach the SPA, regardless of _HOST_ENFORCE.
        # Image fields and link fields use separate allowlists — see
        # photo_sources.is_photo_*_url_allowed.
        thumb = d.get("thumbnail_url")
        if not thumb or not photo_sources.is_photo_image_url_allowed(thumb):
            d["thumbnail_url"] = None
            d["large_url"]     = None
            d["link_url"]      = None
            d["photographer"]  = None
            d["is_type_photo"] = False
        else:
            if not photo_sources.is_photo_image_url_allowed(d.get("large_url")):
                d["large_url"] = None
            if not photo_sources.is_photo_link_url_allowed(d.get("link_url")):
                d["link_url"] = None
        aircraft.append(d)

    return {"total": total, "aircraft": aircraft}


@router.get("/api/aircraft/{icao_hex}/photo",
            response_model=schemas.PhotoResponse | None,
            response_model_exclude_unset=True)
async def api_aircraft_photo(icao_hex: str) -> dict | None:
    icao = _deps._parse_icao_path(icao_hex)
    identity, known = _aircraft_identity_known(_deps.db(), icao)
    if not known:
        # A2612-01: an ICAO this receiver never saw (well-formed but arbitrary)
        # must not drive the upstream photo ladder or write a photos row. 200
        # null, same contract as BUG-9 (the SPA renders nothing for null).
        return None
    type_code = identity.get("type_code")
    type_desc = identity.get("type_desc")
    specific = await _photos._fetch_photo(icao)
    if specific:
        return _photos._annotate_photo(specific, is_type=False)
    type_photo = await _photos._fetch_type_photo(type_code)
    return _photos._annotate_photo(type_photo, is_type=True, type_code=type_code, type_desc=type_desc)


@router.get("/api/airlines/{prefix}/flights")
def api_airline_flights(
    prefix: str,
    limit: int = Query(config.DEFAULT_PAGE_SIZE, ge=1, le=config.MAX_PAGE_SIZE),
    offset: int = Query(0, ge=0, le=500_000),
) -> dict:
    conn = _deps.db()
    p = prefix.upper()[:3]
    total = conn.execute(
        "SELECT COUNT(*) AS n FROM flights f WHERE f.callsign LIKE ?",
        (p + "%",),
    ).fetchone()["n"]
    rows = conn.execute(
        f"""
        SELECT {_deps._FLIGHT_COLS}
        FROM flights f {_deps._FLIGHT_JOIN}
        WHERE f.callsign LIKE ?
        ORDER BY f.first_seen DESC
        LIMIT ? OFFSET ?
        """,
        (p + "%", limit, offset),
    ).fetchall()
    return {"total": total, "airline": p, "flights": [dict(r) for r in rows]}


@router.get("/api/types/{aircraft_type}/flights")
def api_type_flights(
    aircraft_type: str,
    limit: int = Query(config.DEFAULT_PAGE_SIZE, ge=1, le=config.MAX_PAGE_SIZE),
    offset: int = Query(0, ge=0, le=500_000),
) -> dict:
    conn = _deps.db()
    t = aircraft_type.upper()
    # PY-2 (Audit 2026-05-31): COUNT needs to match the list query — both
    # must include adsbx_overrides so a flight whose type is only known
    # via adsbx still shows up here.
    total = conn.execute(
        "SELECT COUNT(*) AS n FROM flights f "
        "LEFT JOIN aircraft_db     adb ON adb.icao_hex = f.icao_hex "
        "LEFT JOIN adsbx_overrides axo ON axo.icao_hex = f.icao_hex "
        f"WHERE {_deps._ENRICH_TYPE} = ?",
        (t,),
    ).fetchone()["n"]
    rows = conn.execute(
        f"""
        SELECT {_deps._FLIGHT_COLS}
        FROM flights f {_deps._FLIGHT_JOIN}
        WHERE {_deps._ENRICH_TYPE} = ?
        ORDER BY f.first_seen DESC
        LIMIT ? OFFSET ?
        """,
        (t, limit, offset),
    ).fetchall()
    return {"total": total, "aircraft_type": t, "flights": [dict(r) for r in rows]}
