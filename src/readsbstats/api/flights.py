"""Flight list, detail, positions, chart, export, photo endpoints."""

from __future__ import annotations

import csv
import io
from datetime import datetime

from fastapi import APIRouter, HTTPException, Path, Query
from fastapi.responses import Response, StreamingResponse

from .. import config, database, downsample, enrichment, posenc, schemas
from . import _deps, _photos


router = APIRouter()

# v6 positions store scaled INTEGERs (posenc); decode lat/gs/track/rssi in
# SQL (NULL propagates through the division) and the source code in Python.
_POSITION_COLS_SQL = """ts, lat / 100000.0 AS lat, lon / 100000.0 AS lon,
               alt_baro, alt_geom, gs / 10.0 AS gs, track / 10.0 AS track,
               baro_rate, rssi / 10.0 AS rssi, source"""


def _csv_text(value: str | None) -> str:
    """A text cell for the CSV export. Spreadsheets run a cell that starts with
    one of these characters as a formula, and texts such as the callsign come
    from whoever transmits them; a leading ' makes it plain text (OWASP)."""
    if not value:
        return ""
    return f"'{value}" if value[0] in "=+-@\t\r\n" else value


def _position_row_dict(row) -> dict:
    """Row → response dict; positions.source (int code) becomes the public
    `source_type` field (string) — API contract unchanged from v5."""
    d = dict(row)
    d["source_type"] = posenc.decode_source(d.pop("source"))
    return d


@router.get("/api/flights")
def api_flights(
    date: str | None = Query(None, description="YYYY-MM-DD (receiver local time)"),
    date_from: str | None = Query(None, description="YYYY-MM-DD inclusive range start (receiver local time)"),
    date_to:   str | None = Query(None, description="YYYY-MM-DD inclusive range end (receiver local time)"),
    from_ts: int | None = Query(None, alias="from", ge=-_deps.EPOCH_MAX, le=_deps.EPOCH_MAX,
        description="Unix timestamp range start (browser-local midnight)"),
    to_ts:   int | None = Query(None, alias="to",   ge=-_deps.EPOCH_MAX, le=_deps.EPOCH_MAX,
        description="Unix timestamp range end (browser-local midnight of next day)"),
    icao: str | None = Query(None),
    callsign: str | None = Query(None),
    registration: str | None = Query(None),
    aircraft_type: str | None = Query(None),
    source: str | None = Query(None, description="adsb | mlat | mixed | other"),
    flags: str | None = Query(None, description="military | interesting | anonymous"),
    squawk: str | None = Query(None),
    origin: str | None = Query(None, description="departure airport, 4-char ICAO code"),
    dest: str | None = Query(None, description="destination airport, 4-char ICAO code"),
    airport: str | None = Query(None, description="airport at either end, 4-char ICAO code"),
    has_acars: bool | None = Query(None, description="only flights with VDL2/ACARS (opt-in)"),
    sort_by: str | None = Query(None),
    sort_dir: str | None = Query(None, description="asc | desc"),
    limit: int = Query(config.DEFAULT_PAGE_SIZE, ge=1, le=config.MAX_PAGE_SIZE),
    offset: int = Query(0, ge=0, le=500_000),
) -> dict:
    conn = _deps.db()
    # Only surface the VDL2 `has_acars` column/filter when vdl2.db is actually
    # attached (RSBS_VDL2_ENABLED + file present). Otherwise the param is ignored
    # and the query is identical to the no-VDL2 build. Re-attempt the attach per
    # request (idempotent) so a vdl2.db that appears AFTER this thread's core
    # connection was created still gets picked up without a web restart.
    _deps._maybe_attach_vdl2(conn)
    show_acars = _deps.vdl2_attached(conn)
    where, params = _deps._build_flight_filter(
        date, icao, callsign, registration, aircraft_type, source, flags, squawk,
        date_from=date_from, date_to=date_to, from_ts=from_ts, to_ts=to_ts,
        origin=origin, dest=dest, airport=airport,
        has_acars=(True if (has_acars and show_acars) else None),
    )

    # Only JOIN extra tables for COUNT when filters need them
    needs_join = registration or aircraft_type or flags
    count_join = _deps._FLIGHT_JOIN if needs_join else ""
    total_row = conn.execute(
        f"SELECT COUNT(*) AS n FROM flights f {count_join} {where}", params
    ).fetchone()
    total = total_row["n"] if total_row else 0

    sort_col = _deps._SORT_COLS.get(sort_by or "", "f.first_seen")
    sort_order = "ASC" if sort_dir == "asc" else "DESC"

    acars_col = f", {_deps._HAS_ACARS_EXPR}" if show_acars else ""
    rows = conn.execute(
        f"""
        SELECT {_deps._FLIGHT_COLS}{acars_col}
        FROM flights f {_deps._FLIGHT_JOIN}
        {where}
        ORDER BY {sort_col} {sort_order}
        LIMIT ? OFFSET ?
        """,
        params + [limit, offset],
    ).fetchall()

    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "flights": [dict(r) for r in rows],
    }


@router.get("/api/flights/export.csv")
def api_flights_export(
    date: str | None = Query(None, description="YYYY-MM-DD (receiver local time)"),
    date_from: str | None = Query(None, description="YYYY-MM-DD inclusive range start (receiver local time)"),
    date_to:   str | None = Query(None, description="YYYY-MM-DD inclusive range end (receiver local time)"),
    from_ts: int | None = Query(None, alias="from", ge=-_deps.EPOCH_MAX, le=_deps.EPOCH_MAX,
        description="Unix timestamp range start (browser-local midnight)"),
    to_ts:   int | None = Query(None, alias="to", ge=-_deps.EPOCH_MAX, le=_deps.EPOCH_MAX,
        description="Unix timestamp range end (browser-local midnight of next day)"),
    icao: str | None = Query(None),
    callsign: str | None = Query(None),
    registration: str | None = Query(None),
    aircraft_type: str | None = Query(None),
    source: str | None = Query(None, description="adsb | mlat | mixed | other"),
    flags: str | None = Query(None, description="military | interesting | anonymous"),
    squawk: str | None = Query(None),
    origin: str | None = Query(None, description="departure airport, 4-char ICAO code"),
    dest: str | None = Query(None, description="destination airport, 4-char ICAO code"),
    airport: str | None = Query(None, description="airport at either end, 4-char ICAO code"),
    has_acars: bool | None = Query(None, description="only flights with VDL2/ACARS (opt-in)"),
    sort_by: str | None = Query(None),
    sort_dir: str | None = Query(None, description="asc | desc"),
) -> Response:
    # Audit 2026-05-26: accept the same epoch from/to params the History
    # page sends to /api/flights. Without these the export ignored the
    # visible date range and produced an unfiltered CSV.
    filter_args = (date, icao, callsign, registration, aircraft_type, source, flags, squawk)
    filter_kw = dict(
        date_from=date_from, date_to=date_to, from_ts=from_ts, to_ts=to_ts,
        origin=origin, dest=dest, airport=airport,
    )
    # Validate eagerly (400 before the stream starts). The has_acars clause
    # references the `vdl2db` schema, which only exists on a connection that
    # successfully ATTACHed it — and the stream runs on its own connection — so
    # the final WHERE is built inside the generator, after the attach check.
    _deps._build_flight_filter(*filter_args, **filter_kw)
    sort_col = _deps._SORT_COLS.get(sort_by or "", "f.first_seen")
    sort_order = "ASC" if sort_dir == "asc" else "DESC"

    def _iter_csv():
        # Audit 17: a streamed CSV download can be slow or abandoned. Iterating
        # the cursor on the per-thread request connection would pin its WAL read
        # snapshot for the entire transfer and defer checkpointing. Use a
        # dedicated short-lived connection that we close when the generator
        # finishes. In tests `_deps._db` is an injected (in-memory) connection
        # with no file to reopen — reuse it and don't close it.
        own_conn = None
        if _deps._db is not None:
            export_conn = _deps._db
        else:
            own_conn = database.connect(uri=True)
            export_conn = own_conn
        try:
            # Same semantics as api_flights: the filter applies only when
            # vdl2.db is attached on the connection that runs the query,
            # otherwise it is ignored (never "no such table" mid-stream).
            use_acars = False
            if has_acars:
                _deps._maybe_attach_vdl2(export_conn)
                use_acars = _deps.vdl2_attached(export_conn)
            where, params = _deps._build_flight_filter(
                *filter_args, **filter_kw, has_acars=(True if use_acars else None),
            )
            # Audit-13 A13-055: stream rows instead of materialising the entire
            # CSV in memory. On a Pi 4 a 50k-row export previously buffered a
            # multi-MB StringIO before the first byte hit the wire.
            sql = f"""
                SELECT {_deps._FLIGHT_COLS}
                FROM flights f {_deps._FLIGHT_JOIN}
                {where}
                ORDER BY {sort_col} {sort_order}
                LIMIT ?
                """
            bind = params + [config.MAX_EXPORT_ROWS]

            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(_deps._CSV_COLS)
            yield buf.getvalue()
            buf.seek(0); buf.truncate(0)

            cursor = export_conn.execute(sql, bind)
            while True:
                chunk = cursor.fetchmany(1000)
                if not chunk:
                    break
                for r in chunk:
                    writer.writerow([
                        _deps._fmt_ts(r["first_seen"]), _deps._fmt_ts(r["last_seen"]), r["duration_sec"],
                        r["icao_hex"], _csv_text(r["callsign"]), _csv_text(r["registration"]),
                        _csv_text(r["aircraft_type"]), _csv_text(r["type_desc"]),
                        _csv_text(r["squawk"]), _csv_text(r["category"]),
                        _csv_text(r["primary_source"]),
                        r["max_alt_baro"], r["max_gs"],
                        round(r["max_distance_nm"], 1) if r["max_distance_nm"] is not None else "",
                        r["total_positions"], r["adsb_positions"], r["mlat_positions"],
                        _csv_text(r["origin_icao"]), _csv_text(r["dest_icao"]),
                    ])
                yield buf.getvalue()
                buf.seek(0); buf.truncate(0)
        finally:
            if own_conn is not None:
                own_conn.close()

    # A2612-11: build the name from the parsed day (already validated above) so
    # it is ASCII + zero-padded; strptime accepts non-ASCII digits in %Y and
    # unpadded fields, which would otherwise crash the latin-1 header encode.
    filename = (f"flights_{datetime.strptime(date, '%Y-%m-%d').date().isoformat()}.csv"
                if date else "flights.csv")
    return StreamingResponse(
        _iter_csv(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/api/flights/{flight_id}", response_model=schemas.FlightDetailResponse,
            response_model_exclude_unset=True)
def api_flight_detail(
    flight_id: int = Path(..., ge=1, le=_deps.ID_MAX),
    include_positions: bool = Query(False),
) -> dict:
    conn = _deps.db()
    flight = conn.execute(
        f"SELECT {_deps._FLIGHT_COLS} FROM flights f {_deps._FLIGHT_JOIN} WHERE f.id = ?",
        (flight_id,),
    ).fetchone()
    if flight is None:
        raise HTTPException(404, "Flight not found")

    # BE-10: the raw position timeline is no longer embedded by default —
    # the SPA pulls it from /positions (paginated) and /positions/chart
    # (downsampled). `include_positions=true` restores the full embed for
    # any non-frontend consumer.
    positions = []
    if include_positions:
        positions = conn.execute(
            f"""
            SELECT {_POSITION_COLS_SQL}
            FROM positions
            WHERE flight_id = ?
            ORDER BY ts
            """,
            (flight_id,),
        ).fetchall()

    # Enrich callsign → airline name
    flight_dict = dict(flight)
    flight_dict["airline_name"] = enrichment.lookup_airline(conn, flight_dict.get("callsign"))

    other_flights = conn.execute(
        f"""
        SELECT {_deps._FLIGHT_COLS}
        FROM flights f {_deps._FLIGHT_JOIN}
        WHERE f.icao_hex = ? AND f.id != ?
        ORDER BY f.first_seen DESC
        LIMIT 10
        """,
        (flight["icao_hex"], flight_id),
    ).fetchall()

    return {
        "flight": flight_dict,
        "positions": [_position_row_dict(p) for p in positions],
        "other_flights": [dict(f) for f in other_flights],
        "receiver_lat": config.RECEIVER_LAT,
        "receiver_lon": config.RECEIVER_LON,
    }


@router.get("/api/flights/{flight_id}/positions",
            response_model=schemas.FlightPositionsResponse,
            response_model_exclude_unset=True)
def api_flight_positions(
    flight_id: int = Path(..., ge=1, le=_deps.ID_MAX),
    limit: int = Query(_deps._POSITIONS_DEFAULT_LIMIT, ge=1, le=_deps._POSITIONS_MAX_LIMIT),
    offset: int = Query(0, ge=0, le=_deps.ID_MAX),
) -> dict:
    """Paginated raw positions for inspection. Uses the new
    ``idx_positions_flight_ts`` composite (3a) for the
    ``WHERE flight_id = ? ORDER BY ts LIMIT ? OFFSET ?`` pattern."""
    conn = _deps.db()
    total = conn.execute(
        "SELECT COUNT(*) AS n FROM positions WHERE flight_id = ?",
        (flight_id,),
    ).fetchone()["n"]
    rows = conn.execute(
        f"""
        SELECT {_POSITION_COLS_SQL}
        FROM positions
        WHERE flight_id = ?
        ORDER BY ts
        LIMIT ? OFFSET ?
        """,
        (flight_id, limit, offset),
    ).fetchall()
    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "positions": [_position_row_dict(r) for r in rows],
    }


@router.get("/api/flights/{flight_id}/positions/chart",
            response_model=schemas.FlightPositionsChartResponse,
            response_model_exclude_unset=True)
def api_flight_positions_chart(
    flight_id: int = Path(..., ge=1, le=_deps.ID_MAX),
    target: int = Query(_deps._CHART_DEFAULT_TARGET, ge=2, le=_deps._CHART_MAX_TARGET),
) -> dict:
    """LTTB-downsampled positions for chart/map rendering.

    Picks ``target`` rows from the full positions stream using altitude
    as the LTTB signal, or ground speed when most rows have no altitude. The same row picks
    drive every parallel series in the response so the chart, map
    polyline, and any future overlay stay row-aligned.
    """
    conn = _deps.db()
    # Chart rows intentionally omit rssi (response_model_exclude_unset keeps
    # the payload lean) — same v6 decode as _POSITION_COLS_SQL otherwise.
    rows = conn.execute(
        """
        SELECT ts, lat / 100000.0 AS lat, lon / 100000.0 AS lon,
               alt_baro, alt_geom, gs / 10.0 AS gs, track / 10.0 AS track,
               baro_rate, source
        FROM positions
        WHERE flight_id = ?
        ORDER BY ts
        """,
        (flight_id,),
    ).fetchall()

    if not rows:
        return {"total": 0, "target": target, "positions": []}

    # One column for the whole flight: feet and knots in one series would look
    # like a jump. A missing value repeats the previous (or first) known one.
    n_alt = sum(r["alt_baro"] is not None for r in rows)
    n_gs = sum(r["gs"] is not None for r in rows)
    column = "alt_baro" if n_alt >= min(n_gs, len(rows) / 2) else "gs"
    y = next((r[column] for r in rows if r[column] is not None), 0.0)
    signal: list[tuple[float, float]] = []
    for r in rows:
        if r[column] is not None:
            y = r[column]
        signal.append((float(r["ts"]), float(y)))

    indices = downsample.lttb_indices(signal, target)
    picked = [_position_row_dict(rows[i]) for i in indices]
    return {
        "total": len(rows),
        "target": target,
        "positions": picked,
    }


@router.get("/api/flights/{flight_id}/photo",
            response_model=schemas.PhotoResponse | None,
            response_model_exclude_unset=True)
async def api_flight_photo(flight_id: int = Path(..., ge=1, le=_deps.ID_MAX)) -> dict | None:
    row = _deps.db().execute(
        """
        SELECT t.icao_hex, t.type_code,
               COALESCE(
                   CASE WHEN t.adb_tc IS t.type_code THEN t.adb_td END,
                   CASE WHEN t.axo_tc IS t.type_code THEN t.axo_td END,
                   (SELECT type_desc FROM aircraft_db
                     WHERE type_code = t.type_code AND type_desc IS NOT NULL
                     LIMIT 1),
                   t.ftype) AS type_desc
        FROM (
            SELECT f.icao_hex, f.aircraft_type AS ftype,
                   adb.type_code AS adb_tc, adb.type_desc AS adb_td,
                   axo.type_code AS axo_tc, axo.type_desc AS axo_td,
                   COALESCE(f.aircraft_type, adb.type_code, axo.type_code) AS type_code
            FROM flights f
            LEFT JOIN aircraft_db     adb ON adb.icao_hex = f.icao_hex
            LEFT JOIN adsbx_overrides axo ON axo.icao_hex = f.icao_hex
            WHERE f.id = ?
        ) t
        """,
        (flight_id,),
    ).fetchone()
    if not row:
        raise HTTPException(404)
    specific = await _photos._fetch_photo(row["icao_hex"])
    if specific:
        return _photos._annotate_photo(specific, is_type=False)
    type_photo = await _photos._fetch_type_photo(row["type_code"])
    return _photos._annotate_photo(type_photo, is_type=True,
                                   type_code=row["type_code"], type_desc=row["type_desc"])
