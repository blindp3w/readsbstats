"""VDL2 / ACARS read-only API (opt-in; included only when RSBS_VDL2_ENABLED).

Message data is read from the SEPARATE ``vdl2.db`` via ``vdl2.db.web_conn()``;
core ``history.db`` is read only for `_airline_names` (airline names for the
stats card) and, with vdl2.db ATTACHed read-only, for the flights `has_acars`
filter/badge and the stats flights-overlap % (`_flights_overlap_pct`). All handlers are ``def`` (FastAPI runs them in the threadpool;
they only SELECT). Full-text search uses FTS5 when available and falls back to
``LIKE`` otherwise (Pi SQLite-version skew).
"""
from __future__ import annotations

import contextlib
import logging
import re
import sqlite3
import threading
import time

from fastapi import APIRouter, HTTPException, Query

from .. import cache, config, schemas
from ..vdl2 import adsc
from ..vdl2 import db as vdl2_db
from ..vdl2 import h1rep, h1route
from ..vdl2 import m1bpos
from ..vdl2 import normalize
from ..vdl2 import oooi
from ..vdl2 import positions as vdl2_positions
from ..vdl2 import rte
from . import _deps

log = logging.getLogger("vdl2.api")
router = APIRouter()


@contextlib.contextmanager
def _vdl2_guard():
    """Map any VDL2 DB failure (open/attach/query) to a stable 503 so a
    missing/corrupt vdl2.db never surfaces as a 500. (HTTPException — e.g. the
    404 from _parse_icao_path — passes through untouched.)"""
    try:
        yield
    except sqlite3.Error as exc:
        raise HTTPException(503, "VDL2 database unavailable") from exc


def _check_window(since: int | None, until: int | None) -> None:
    if since is not None and until is not None and until <= since:
        raise HTTPException(400, "until must be greater than since")


# MAX(ts) is a single descent of idx_vdl2_ts (ts DESC) — O(1). Don't add
# COUNT(*) here: it scans the whole (hundreds of MB) table and made /api/health
# take tens of seconds on a cold disk right after a restart.
_HEALTH_NEWEST_SQL = "SELECT MAX(ts) AS newest FROM vdl2_messages"


def vdl2_health() -> dict:
    """VDL2 status block for /api/health (the single source of the runtime
    availability bits the SPA gates on). Never raises — a broken vdl2.db yields
    `available: false` with the rest omitted, not a 500.

    Cached briefly: /api/health is polled by the SPA, so we avoid per-poll DB
    work on the Pi. The probe itself is cheap (an index lookup, no row count —
    exact totals are in /api/vdl2/stats).
    `available` = vdl2.db queryable (drives the Messages tab/Stats); `attach_available`
    = the read-only ATTACH usable (drives the History has_acars filter/badge)."""
    cached = cache._get_cache("vdl2-health")
    if cached is not None:
        return cached
    if not config.VDL2_ENABLED:
        out: dict = {"enabled": False, "available": False}
        cache._set_cache("vdl2-health", out)
        return out
    out = {"enabled": True, "available": False}
    try:
        conn = vdl2_db.web_conn()
        out["schema_version"] = conn.execute("PRAGMA user_version").fetchone()[0]
        out["fts"] = vdl2_db.has_fts(conn)
        row = conn.execute(_HEALTH_NEWEST_SQL).fetchone()
        out["newest_ts"] = row["newest"]
        out["newest_age_sec"] = (
            int(time.time()) - row["newest"] if row["newest"] is not None else None
        )
        out["available"] = True
    except sqlite3.Error:
        pass
    try:
        out["attach_available"] = _deps.vdl2_attached(_deps.db())
    except sqlite3.Error:
        out["attach_available"] = False
    cache._set_cache("vdl2-health", out)
    return out

# Columns returned in list responses — excludes the bulky verbatim ``raw`` JSON.
_LIST_COLS = (
    "id, ts, icao_hex, registration, flight, label, mode, block_id, ack, "
    "msgno, freq, station_id, toaddr, dsta, lat, lon, alt, epu, app_name, "
    "app_ver, body, decoder, sublabel, mfi, more, superseded"
)


def _fts_match(q: str) -> str:
    """Build an FTS5 MATCH expr from user input: tokenize, quote each term as a
    phrase (so punctuation can't raise a syntax error), and AND them — so
    'gate EPWA' matches messages containing both terms, not only the exact
    adjacent phrase. Capped at 8 terms."""
    # Drop terms with no letter/digit ('-', '.', '_', '---'): unicode61 treats
    # them as separators, so they'd be zero-token phrases that match no row and
    # sink the whole AND. Filter before the cap; note '_' is \w in Python.
    terms = [
        t for t in re.findall(r"[\w.-]+", q, flags=re.UNICODE) if re.search(r"[^\W_]", t)
    ]
    if not terms:
        return '""'
    return " AND ".join('"' + t.replace('"', '""') + '"' for t in terms[:8])


_HEX_PREFIX_RE = re.compile(r"[0-9a-f]{1,6}")
_LIKE_SPECIALS = frozenset("%_\\")


def _like_prefix(value: str) -> str:
    """Escape LIKE wildcards in user input, then append ``%`` for a prefix match.
    Pair with ``ESCAPE '\\'`` in the SQL."""
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return escaped + "%"


def _like_contains(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return "%" + escaped + "%"


def _rows_to_messages(rows) -> list[dict]:
    out: list[dict] = []
    for r in rows:
        d = dict(r)
        body = d.get("body")
        if body:
            # dumpvdl2 strips the '#<SL>B[/<MFI> ]' prefix into sublabel/mfi; rebuild
            # it for the prefix-keyed parsers (the returned body stays as stored).
            text = normalize.acars_text(body, d.get("sublabel"), d.get("mfi"))
            # Filed route from the two body shapes that carry one: #M1BPOS /RP:
            # blocks and Teledyne RTE messages. Only set when parseable ->
            # exclude_unset omits it elsewhere.
            route = None
            if text.startswith("#M1BPOS"):
                route = m1bpos.parse_route(text)
            elif rte.is_rte(text):
                route = rte.parse_route(text)
            if route is not None:
                d["filed_route"] = route
        out.append(d)
    return out


def _query_messages(
    *, limit: int, before_id: int | None, label: str | None,
    hex_: str | None, reg: str | None, since: int | None, until: int | None,
    q: str | None, icao_eq: str | None = None, fragments: bool = False,
) -> dict:
    conn = vdl2_db.web_conn()
    where: list[str] = []
    params: list = []
    if not fragments:
        # Hide earlier blocks of a multi-block message once its final block carries
        # the full text (marked at ingest / by the backfill; NULL-safe).
        where.append("superseded IS NOT 1")
    if icao_eq is not None:
        where.append("icao_hex = ?")
        params.append(icao_eq)
    if before_id is not None:
        where.append("id < ?")
        params.append(before_id)
    if label:
        # Labels are uppercased at ingest (normalize._label), so match case-insensitively.
        where.append("label = ?")
        params.append(label[:64].upper())
    if hex_:
        h = hex_.lower()[:64]
        # A LIKE ... ESCAPE with a bound pattern can't use the index (full scan of
        # the table), so express the common hex input as an equality / prefix range
        # that idx_vdl2_icao_id serves. '~' sorts after every hex digit.
        if _HEX_PREFIX_RE.fullmatch(h):
            if len(h) == 6:
                where.append("icao_hex = ?")
                params.append(h)
            else:
                where.append("icao_hex >= ? AND icao_hex < ?")
                params.extend([h, h + "~"])
        else:
            where.append("icao_hex LIKE ? ESCAPE '\\'")
            params.append(_like_prefix(h))
    if reg:
        reg = reg[:64]
        if _LIKE_SPECIALS.isdisjoint(reg):
            # No wildcards to escape → plain LIKE (no ESCAPE), which the NOCASE
            # idx_vdl2_reg_id serves; ESCAPE would force a full scan.
            where.append("registration LIKE ? COLLATE NOCASE")
            params.append(reg + "%")
        else:
            where.append("registration LIKE ? ESCAPE '\\' COLLATE NOCASE")
            params.append(_like_prefix(reg))
    if since is not None:
        where.append("ts >= ?")
        params.append(since)
    if until is not None:
        where.append("ts < ?")
        params.append(until)

    def _run(use_fts: bool):
        w, p = list(where), list(params)
        if q:
            if use_fts:
                w.append("id IN (SELECT rowid FROM vdl2_fts WHERE vdl2_fts MATCH ?)")
                p.append(_fts_match(q))
            elif len(q.strip()) >= 2:
                # LIKE '%x%' on a 1-char term is a useless full scan — skip it.
                w.append("body LIKE ? ESCAPE '\\'")
                p.append(_like_contains(q.strip()))
            else:
                # BUG-4/F09: no FTS and the term is too short to LIKE. The user
                # DID supply a search term, so a too-short term must match
                # nothing — never silently fall through to the unfiltered
                # newest-N feed. A guaranteed-false predicate yields [].
                w.append("0")
        sql = f"SELECT {_LIST_COLS} FROM vdl2_messages"
        if w:
            sql += " WHERE " + " AND ".join(w)
        sql += " ORDER BY id DESC LIMIT ?"
        p.append(limit)
        return conn.execute(sql, p).fetchall()

    # Prefer FTS5 when the index exists, but never 500 if the running SQLite
    # build can't actually run MATCH (build/DB version skew) — fall back to LIKE.
    try:
        rows = _run(use_fts=bool(q) and vdl2_db.has_fts(conn))
    except sqlite3.OperationalError:
        rows = _run(use_fts=False)
    messages = _rows_to_messages(rows)
    next_before_id = messages[-1]["id"] if len(messages) == limit else None
    return {"messages": messages, "next_before_id": next_before_id}


@router.get("/api/vdl2/messages", response_model=schemas.Vdl2MessagesResponse,
            response_model_exclude_unset=True)
def api_vdl2_messages(
    limit: int = Query(100, ge=1, le=100),
    before_id: int | None = Query(None, ge=1, le=2**62),
    label: str | None = Query(None, max_length=64),
    hex: str | None = Query(None, max_length=64),
    reg: str | None = Query(None, max_length=64),
    q: str | None = Query(None, max_length=200),
    since: int | None = Query(None, ge=0, le=10_000_000_000),
    until: int | None = Query(None, ge=0, le=10_000_000_000),
    fragments: bool = Query(False),
) -> dict:
    """Newest-first message feed (by ingest id) with optional filters + full-text
    search. Keyset pagination via ``before_id`` (pass the previous response's
    ``next_before_id`` to load older messages). Earlier blocks of a multi-block
    message whose final block carries the full text (``superseded``) are hidden;
    ``fragments=true`` includes them."""
    _check_window(since, until)
    with _vdl2_guard():
        return _query_messages(
            limit=limit, before_id=before_id, label=label, hex_=hex, reg=reg,
            since=since, until=until, q=q, fragments=fragments,
        )


@router.get("/api/vdl2/messages/{icao_hex}", response_model=schemas.Vdl2MessagesResponse,
            response_model_exclude_unset=True)
def api_vdl2_aircraft(
    icao_hex: str,
    limit: int = Query(100, ge=1, le=100),
    before_id: int | None = Query(None, ge=1, le=2**62),
    q: str | None = Query(None, max_length=200),
    since: int | None = Query(None, ge=0, le=10_000_000_000),
    until: int | None = Query(None, ge=0, le=10_000_000_000),
    fragments: bool = Query(False),
) -> dict:
    """All messages from one airframe (by ICAO hex), newest-first. ``since``/
    ``until`` (epoch) scope it to a flight window for the flight-detail panel.
    Superseded block fragments are hidden unless ``fragments=true``."""
    hexv = _deps._parse_icao_path(icao_hex)
    _check_window(since, until)
    with _vdl2_guard():
        return _query_messages(
            limit=limit, before_id=before_id, label=None, hex_=None, reg=None,
            since=since, until=until, q=q, icao_eq=hexv, fragments=fragments,
        )


def _airline_names(codes: list[str]) -> dict[str, str]:
    """Resolve 2-char IATA airline codes → names via the core history.db
    `airlines` table (airlines live there, not in vdl2.db). ACARS `flight` ids
    are IATA-format (e.g. 'LO6550'), so we key on `iata_code`, not `icao_code`.
    Degrades to {} on any error so the stats card still shows codes."""
    codes = [c for c in codes if c]
    if not codes:
        return {}
    try:
        core = _deps.db()
        ph = ",".join("?" * len(codes))
        rows = core.execute(
            f"SELECT iata_code, name FROM airlines WHERE iata_code IN ({ph})", codes
        ).fetchall()
        return {r["iata_code"]: r["name"] for r in rows if r["iata_code"] and r["name"]}
    except sqlite3.Error:
        return {}


# Stats single-flight: the full aggregates take minutes on a cold Pi, so concurrent
# cache misses (the page polls; several tabs/threads can miss together) must share
# one compute instead of each starting their own. Separate locks so the cheap
# summary never queues behind a full compute.
_stats_lock = threading.Lock()
_stats_summary_lock = threading.Lock()
_STATS_KEY = "vdl2-stats"
_STATS_SUMMARY_KEY = "vdl2-stats-summary"
_STATS_SUMMARY_FIELDS = ("total", "last_hour", "aircraft")


def _single_flight(key: str, lock: threading.Lock, compute, what: str) -> dict:
    """Cache-or-compute with the stampede guard: check cache → take ``lock`` →
    re-check (a thread that waited finds the winner's result) → compute → cache."""
    cached = cache._get_cache(key)
    if cached is not None:
        return cached
    with lock:
        cached = cache._get_cache(key)
        if cached is not None:
            return cached
        with _vdl2_guard():
            t0 = time.perf_counter()
            result = compute()
            elapsed_ms = (time.perf_counter() - t0) * 1000
            if elapsed_ms > 250:
                log.warning("vdl2 %s query slow: %.0f ms", what, elapsed_ms)
            cache._set_cache(key, result)
            return result


@router.get("/api/vdl2/stats", response_model=schemas.Vdl2StatsResponse,
            response_model_exclude_unset=True)
def api_vdl2_stats(summary: bool = Query(False)) -> dict:
    """Counts + top labels/airlines + 24h hourly trend for the Stats card.
    Cached (~30 s) since the page polls it and the aggregates scan the table;
    concurrent misses share one compute. ``summary=true`` returns only the
    headline ``total``/``last_hour``/``aircraft`` (cheap; served from the full
    stats when those are already cached)."""
    if not summary:
        return _single_flight(_STATS_KEY, _stats_lock, _compute_stats, "stats")
    full = cache._get_cache(_STATS_KEY)
    if full is not None:
        return {k: full[k] for k in _STATS_SUMMARY_FIELDS}
    return _single_flight(_STATS_SUMMARY_KEY, _stats_summary_lock,
                          _compute_stats_summary, "stats summary")


# Top-N aggregates, module constants so the tests can EXPLAIN them. With the
# background-built idx_vdl2_label_icao / idx_vdl2_flight both are covering-index
# scans (see vdl2.db._DDL_HEAVY_INDEXES).
_TOP_LABELS_SQL = (
    "SELECT label, COUNT(*) AS messages, COUNT(DISTINCT icao_hex) AS aircraft "
    "FROM vdl2_messages WHERE label IS NOT NULL "
    "GROUP BY label ORDER BY messages DESC LIMIT 10"
)
# ACARS flight ids are IATA-format (e.g. 'LO6550'); group on the 2-char
# operator prefix (NOT substr(,1,3), which would split 'LO6550' and 'LO0304'
# into different keys) and resolve names via airlines.iata_code.
_TOP_AIRLINES_SQL = (
    "SELECT substr(flight, 1, 2) AS code, COUNT(*) AS messages "
    "FROM vdl2_messages WHERE flight IS NOT NULL AND length(flight) >= 3 "
    "GROUP BY code ORDER BY messages DESC LIMIT 10"
)


# Ground stations heard in the last 24 h, from DOWNLINK frames only: dumpvdl2's
# `avlc.src.type` is 'Aircraft' for those, so `toaddr` is the ground station. vdlm2dec rows
# have no avlc in `raw` and are excluded by design; `json_valid` guards the few rows
# truncated at the raw cap. SNR matches /api/vdl2/signal (avg of sig_level - noise_level;
# AVG skips rows where either is NULL). Pinned to idx_vdl2_ts (range on ts, created
# by every migrate()): with sqlite_stat1 present the planner otherwise picks a skip-scan of
# idx_vdl2_icao because of COUNT(DISTINCT icao_hex). Module constant so the tests can EXPLAIN it.
_GROUND_STATIONS_LIMIT = 30
_GROUND_STATIONS_SQL = (
    "SELECT toaddr, ROUND(freq, 3) AS freq, COUNT(*) AS frames, "
    "COUNT(DISTINCT icao_hex) AS aircraft, AVG(sig_level - noise_level) AS snr "
    "FROM vdl2_messages INDEXED BY idx_vdl2_ts WHERE ts >= ? AND json_valid(raw) "
    "AND json_extract(raw, '$.vdl2.avlc.src.type') = 'Aircraft' "
    "GROUP BY toaddr, ROUND(freq, 3) "
    f"ORDER BY frames DESC, toaddr, freq LIMIT {_GROUND_STATIONS_LIMIT}"
)


def _ground_stations(conn, now: int) -> list[dict]:
    return [
        {"toaddr": r["toaddr"], "freq": r["freq"], "frames": r["frames"],
         "aircraft": r["aircraft"],
         "snr_db": round(r["snr"], 1) if r["snr"] is not None else None}
        for r in conn.execute(_GROUND_STATIONS_SQL, (now - 86400,)).fetchall()
    ]


def _stats_headline(conn, now: int) -> dict:
    """Single table pass for the three headline counts (stats counts received
    frames, incl. partial blocks and superseded fragments, by design — they
    measure the feed, not distinct messages)."""
    row = conn.execute(
        """
        SELECT COUNT(*)                        AS total,
               COUNT(*) FILTER (WHERE ts >= ?) AS last_hour,
               COUNT(DISTINCT icao_hex)        AS aircraft
        FROM vdl2_messages
        """,
        (now - 3600,),
    ).fetchone()
    return {"total": row["total"], "last_hour": row["last_hour"],
            "aircraft": row["aircraft"]}


def _compute_stats_summary() -> dict:
    return _stats_headline(vdl2_db.web_conn(), int(time.time()))


def _compute_stats() -> dict:
    conn = vdl2_db.web_conn()
    now = int(time.time())
    headline = _stats_headline(conn, now)

    top_labels = [
        {"label": r["label"], "messages": r["messages"], "aircraft": r["aircraft"]}
        for r in conn.execute(_TOP_LABELS_SQL).fetchall()
    ]

    airline_rows = conn.execute(_TOP_AIRLINES_SQL).fetchall()
    names = _airline_names([r["code"] for r in airline_rows])
    top_airlines = [
        {"code": r["code"], "messages": r["messages"], "name": names.get(r["code"])}
        for r in airline_rows
    ]

    # Last-24h message rate, zero-filled to 24 hourly buckets oldest→newest.
    hourly = _rate_buckets(conn, now, 3600, 24)

    return {
        **headline,
        "top_labels": top_labels,
        "top_airlines": top_airlines,
        "hourly": hourly,
        "ground_stations": _ground_stations(conn, now),
        "flights_overlap_pct": _flights_overlap_pct(),
    }


def _rate_buckets(conn, now: int, unit_sec: int, n: int) -> list[int]:
    """Message count per `unit_sec`-wide bucket for the last `n` buckets,
    zero-filled oldest→newest (index `n-1` is the current partial bucket).

    Keys off ``(now - ts)`` so the current partial bucket lands in the newest
    slot rather than spilling into an (n+1)th bucket that callers would drop.
    Shared by the Stats 24h hourly trend and the reception 60-min sparkline."""
    since = now - unit_sec * n
    counts = {
        r["ago"]: r["c"]
        for r in conn.execute(
            "SELECT CAST((? - ts) / ? AS INT) AS ago, COUNT(*) AS c "
            "FROM vdl2_messages WHERE ts >= ? GROUP BY ago",
            (now, unit_sec, since),
        ).fetchall()
    }
    return [counts.get(n - 1 - i, 0) for i in range(n)]


def _flights_overlap_pct() -> float | None:
    """% of flights in the last 24h whose airframe also transmitted ACARS during
    the flight's window. Runs on the CORE history.db connection with vdl2.db
    ATTACHed read-only (the rest of stats reads the vdl2.db connection). Returns
    None when the ATTACH is unavailable or on any error — must never fail the
    stats card, and must never turn the cached stats payload into a 503.

    Heaviest query in the VDL2 surface (flights scan + correlated EXISTS); it
    rides inside the ~30 s stats cache. The 24h window filters on **first_seen**
    (index-served by idx_flights_first) rather than last_seen (which has no
    index → a full flights scan); the per-row EXISTS is served by idx_vdl2_icao."""
    try:
        core = _deps.db()
        # Re-attempt the attach per request (idempotent) so a vdl2.db created
        # after this thread's core connection opened still attaches.
        _deps._maybe_attach_vdl2(core)
        if not _deps.vdl2_attached(core):
            return None
        since = int(time.time()) - 24 * 3600
        row = core.execute(
            """
            SELECT COUNT(*) AS flights,
                   SUM(CASE WHEN EXISTS(
                       SELECT 1 FROM vdl2db.vdl2_messages v
                       WHERE v.icao_hex = f.icao_hex
                         AND v.ts >= f.first_seen AND v.ts <= f.last_seen
                   ) THEN 1 ELSE 0 END) AS with_acars
            FROM flights f
            WHERE f.first_seen >= ?
            """,
            (since,),
        ).fetchone()
    except sqlite3.Error:
        return None
    flights = row["flights"] or 0
    if not flights:
        return None
    return round(100.0 * (row["with_acars"] or 0) / flights, 1)



@router.get("/api/vdl2/oooi/{icao_hex}", response_model=schemas.Vdl2OooiSummary,
            response_model_exclude_unset=True)
def api_vdl2_oooi(
    icao_hex: str,
    since: int | None = Query(None, ge=0, le=10_000_000_000),
    until: int | None = Query(None, ge=0, le=10_000_000_000),
) -> dict:
    """OOOI block-time summary for one airframe over a flight window. The latest
    slash-TEI DEP/ARR bodies win; where those are absent (the norm on air-side
    feeds) events are synthesized from Q-series QP/QQ/QR/QS compact reports. A
    `route` fills route gaps on events plus the `dsta` destination fallback; the
    first available source wins, in this order: the aircraft's own ATN CM logon,
    an Air France label-26 report, a KLM label-20 `RST` report, an
    airline-defined label-49 movement report, then the H1/label-15 reports
    `r64`, `abs`, `b44`, `fst01` (see `vdl2/h1route.py`). The SPA hides the card when `has_oooi` is false and there is no
    `dsta` or `route`."""
    hexv = _deps._parse_icao_path(icao_hex)
    _check_window(since, until)
    with _vdl2_guard():
        return _compute_oooi(hexv, since, until)


# Bound the OOOI body scan per flight window — generous, but caps a pathological
# airframe with tens of thousands of messages in one window.
_OOOI_SCAN_LIMIT = 1000


# icao-scoped (idx_vdl2_icao / idx_vdl2_icao_id), window-bounded and LIMITed; `sublabel` feeds
# the H1 route parsers (h1route). Module constant so the tests can EXPLAIN it.
_OOOI_SQL = (
    "SELECT body, dsta, ts, label, registration, flight, sublabel "
    "FROM vdl2_messages WHERE {where} AND superseded IS NOT 1 "
    "ORDER BY id DESC LIMIT ?"
)

# Route-source precedence, first hit wins. The first four are the original sources; the
# last four (h1route.py, ADR-0019) rank below them: r64 > abs > b44 > fst01.
_ROUTE_ORDER = ("cm", "label26", "label20", "label49", "r64", "abs", "b44", "fst01")


def _compute_oooi(icao_hex: str, since: int | None, until: int | None) -> dict:
    conn = vdl2_db.web_conn()
    where = ["icao_hex = ?"]
    params: list = [icao_hex]
    if since is not None:
        where.append("ts >= ?")
        params.append(since)
    if until is not None:
        where.append("ts < ?")
        params.append(until)
    params.append(_OOOI_SCAN_LIMIT)
    rows = conn.execute(_OOOI_SQL.format(where=" AND ".join(where)), params).fetchall()

    dep = arr = None
    dsta = None
    q_partials: list[dict] = []
    route49: dict | None = None
    route_cm: dict | None = None
    route26: dict | None = None
    route20: dict | None = None
    h1routes: dict[str, dict] = {}   # newest per h1route source
    # Rows are newest-first, so the first DEP/ARR we parse is the most recent.
    for r in rows:
        if dsta is None and r["dsta"]:
            dsta = r["dsta"]
        lab = r["label"]
        if lab in oooi.Q_PHASES:
            q = oooi.parse_qseries(lab, r["body"])
            if q is not None:
                q_partials.append({**q, "ts": r["ts"],
                                   "registration": r["registration"],
                                   "flight": r["flight"]})
        elif lab == "49" and route49 is None:
            route49 = oooi.parse_label49(r["body"])
        elif lab == "CM" and route_cm is None:
            route_cm = oooi.parse_cm_logon(lab, r["body"])
        elif lab == "26" and route26 is None:
            route26 = oooi.parse_label26(r["body"])
        elif lab == "20" and route20 is None:
            route20 = oooi.parse_label20_rst(r["body"])
        elif lab in ("H1", "15"):
            hr = h1route.parse_route(lab, r["sublabel"], r["body"])
            if hr is not None and hr["source"] not in h1routes:
                h1routes[hr["source"]] = hr
        parsed = oooi.parse_oooi(r["body"])
        if parsed is not None:
            if parsed["type"] == "DEP" and dep is None:
                dep = {**parsed, "ts": r["ts"]}
            elif parsed["type"] == "ARR" and arr is None:
                arr = {**parsed, "ts": r["ts"]}
        # Early exit once slash-TEI gave a complete answer. Accepted trade-off:
        # this can skip a route fill for a TEI event missing DA/DS — and `route`
        # may then be absent from the response because the events already carry
        # it. Rare, and bounded work wins.
        if dep is not None and arr is not None and dsta is not None:
            break

    # Synthesize events from Q-series partials where slash-TEI gave nothing.
    if q_partials and (dep is None or arr is None):
        phases = _dominant_q_phases(q_partials)
        if dep is None:
            dep = _synth_q_event("DEP", phases.get("out"), phases.get("off"))
        if arr is None:
            arr = _synth_q_event("ARR", phases.get("on"), phases.get("in"))

    # Precedence (_ROUTE_ORDER): the aircraft's own CM logon > Air France label 26
    # > KLM label-20 RST > airline-defined label 49 > H1/15 reports r64 > abs >
    # b44 > fst01. Each carries a dep+arr pair: fill route gaps
    # on events, and serve as the `dsta` fallback when nothing else parsed. Only
    # the four contract keys are copied (no eta/runway — ApiModel is extra="allow").
    route: dict | None = None
    found = {"cm": route_cm, "label26": route26, "label20": route20,
             "label49": route49, **h1routes}
    for src in _ROUTE_ORDER:
        rec = found.get(src)
        if rec is not None:
            route = {"dep_icao": rec["dep_icao"], "dest_icao": rec["dest_icao"],
                     "flight": rec.get("flight"), "source": src}
            break
    if route is not None:
        for ev in (dep, arr):
            if ev is not None:
                if ev["dep_icao"] is None:
                    ev["dep_icao"] = route["dep_icao"]
                if ev["dest_icao"] is None:
                    ev["dest_icao"] = route["dest_icao"]
        if dsta is None:
            dsta = route["dest_icao"]

    out = {"dep": dep, "arr": arr, "dsta": dsta, "has_oooi": dep is not None or arr is not None}
    if route is not None:
        out["route"] = route   # only when present: exclude_unset omits the key otherwise
    return out


def _dominant_q_phases(partials: list[dict]) -> dict[str, dict]:
    """Group Q-series partials by city pair and return ``{phase: partial}`` for
    the dominant pair — most distinct phases, ties to the pair with the newest
    partial. A quick turnaround's next-leg OUT report lands inside the flight
    window's slack; without this, its `t_out` would be mixed into this leg's
    synthesized DEP and the card would show a false route mismatch."""
    by_pair: dict[tuple, dict] = {}
    for p in partials:   # newest-first: first hit per pair/phase is the newest
        pair = (p["dep_icao"], p["dest_icao"])
        slot = by_pair.setdefault(pair, {"phases": {}, "newest_ts": p["ts"]})
        slot["phases"].setdefault(p["phase"], p)
    best: dict[str, dict] = {}
    best_key = None
    for slot in by_pair.values():
        key = (len(slot["phases"]), slot["newest_ts"])
        if best_key is None or key > best_key:
            best_key, best = key, slot["phases"]
    return best


def _synth_q_event(ev_type: str, first: dict | None, second: dict | None) -> dict | None:
    """Build a Vdl2OooiEvent-shaped dict from up to two Q-series phase partials
    (DEP: out+off, ARR: on+in), or ``None`` when both are absent. Emits exactly
    the event-contract keys — `schemas.ApiModel` is ``extra="allow"``, so any
    internal key (phase/t/t2) would leak into the JSON response."""
    contributors = [p for p in (first, second) if p is not None]
    if not contributors:
        return None
    newest = max(contributors, key=lambda p: p["ts"])
    t_out = t_off = t_on = t_in = None
    if ev_type == "DEP":
        if first is not None:
            t_out = first["t"]
        if second is not None:
            t_off = second["t"]
            if t_out is None:
                t_out = second.get("t2")   # QQ (OFF) echoes the OUT time
    else:
        if first is not None:
            t_on = first["t"]
        if second is not None:
            t_in = second["t"]
    return {
        "type": ev_type,
        "registration": newest["registration"],
        "flight": newest["flight"],
        "dep_icao": newest["dep_icao"],
        "dest_icao": newest["dest_icao"],
        "t_out": t_out,
        "t_off": t_off,
        "t_on": t_on,
        "t_in": t_in,
        "ts": newest["ts"],
    }


_TIMESERIES_TOP_FREQS = 6


def _timeseries_bucket(span: int) -> int:
    """Bucket width (seconds) for a window span. Mirrors /api/metrics, but with a
    60 s minimum — vdl2_messages are individual rows, so there is no raw mode."""
    if span <= 86_400:
        return 60
    if span <= 604_800:
        return 300
    if span <= 2_592_000:
        return 900
    if span <= 7_776_000:
        return 3600
    return 14400


def _fmt_freq(f: float) -> str:
    return f"{f:g}"


# Largest window the timeseries endpoint will aggregate. The Metrics range picker
# only offers up to 90 d; cap a little above a year so a crafted/buggy request
# (e.g. from=0) can't allocate a multi-million-entry bucket grid on the Pi.
_TIMESERIES_MAX_SPAN = 366 * 86_400


@router.get("/api/vdl2/timeseries", response_model=schemas.Vdl2TimeseriesResponse,
            response_model_exclude_unset=True)
def api_vdl2_timeseries(
    from_ts: int | None = Query(None, alias="from", ge=0, le=10_000_000_000),
    to_ts: int | None = Query(None, alias="to", ge=0, le=10_000_000_000),
) -> dict:
    """Bucketed reception time-series (msgs/min total + per top-frequency) for the
    Metrics page's two VDL2 charts, over the picker's [from, to] window. Columnar
    like /api/metrics so the frontend reuses its chart builders. Not cached — from/to
    are stable per page mount and the SPA holds a 30 s staleTime. The window is
    capped (`_TIMESERIES_MAX_SPAN`) so an over-wide request can't blow up memory."""
    now = int(time.time())
    if to_ts is None:
        to_ts = now
    if from_ts is None:
        from_ts = to_ts - 86_400
    if to_ts <= from_ts:
        raise HTTPException(400, "to must be greater than from")
    if to_ts - from_ts > _TIMESERIES_MAX_SPAN:
        raise HTTPException(400, "window too large")
    with _vdl2_guard():
        t0 = time.perf_counter()
        result = _compute_timeseries(from_ts, to_ts)
        elapsed_ms = (time.perf_counter() - t0) * 1000
        if elapsed_ms > 250:
            log.warning("vdl2 timeseries query slow: %.0f ms", elapsed_ms)
        return result


def _bucket_fill(rows, n: int) -> list[int]:
    """Scatter ``(bi, c)`` rows into a zero-filled list of length ``n``.

    ``rows`` is any iterable of mappings with a ``bi`` bucket index and a ``c``
    count. Out-of-range indices are ignored; buckets with no row stay 0.
    """
    out = [0] * n
    for r in rows:
        i = r["bi"]
        if 0 <= i < n:
            out[i] = r["c"]
    return out


def _compute_timeseries(from_ts: int, to_ts: int) -> dict:
    conn = vdl2_db.web_conn()
    bucket = _timeseries_bucket(to_ts - from_ts)

    total = conn.execute(
        "SELECT COUNT(*) AS n FROM vdl2_messages WHERE ts >= ? AND ts < ?",
        (from_ts, to_ts),
    ).fetchone()["n"]
    newest = conn.execute("SELECT MAX(ts) AS newest FROM vdl2_messages").fetchone()["newest"]

    top = [
        r["f"] for r in conn.execute(
            "SELECT ROUND(freq, 3) AS f, COUNT(*) AS c FROM vdl2_messages "
            "WHERE freq IS NOT NULL AND ts >= ? AND ts < ? "
            "GROUP BY f ORDER BY c DESC, f LIMIT ?",
            (from_ts, to_ts, _TIMESERIES_TOP_FREQS),
        ).fetchall()
    ]

    n = max(1, (to_ts - from_ts + bucket - 1) // bucket)
    buckets = [from_ts + i * bucket for i in range(n)]
    n = len(buckets)

    rate = _bucket_fill(
        conn.execute(
            "SELECT CAST((ts - ?) / ? AS INT) AS bi, COUNT(*) AS c FROM vdl2_messages "
            "WHERE ts >= ? AND ts < ? GROUP BY bi",
            (from_ts, bucket, from_ts, to_ts),
        ).fetchall(),
        n,
    )

    # Per-frequency columns: a single O(rows) scatter into pre-zeroed columns
    # (one per top freq). _bucket_fill is 1-D so it can't fold the grouped scatter
    # in without re-scanning per freq; the inline pass keeps it O(rows).
    cols = {f: [0] * n for f in top}
    if top:
        topset = set(top)
        for r in conn.execute(
            "SELECT CAST((ts - ?) / ? AS INT) AS bi, ROUND(freq, 3) AS f, COUNT(*) AS c "
            "FROM vdl2_messages "
            "WHERE freq IS NOT NULL AND ts >= ? AND ts < ? GROUP BY bi, f",
            (from_ts, bucket, from_ts, to_ts),
        ).fetchall():
            if r["f"] in topset:
                i = r["bi"]
                if 0 <= i < n:
                    cols[r["f"]][i] = r["c"]

    per_min = 60.0 / bucket

    def norm(counts: list[int]) -> list[float]:
        return [round(c * per_min, 2) for c in counts]

    data = [[float(b) for b in buckets], norm(rate)] + [norm(cols[f]) for f in top]
    return {
        "bucket_seconds": bucket,
        "metrics": ["rate"] + [_fmt_freq(f) for f in top],
        "freqs": top,
        "total": total,
        "newest_ts": newest,
        "newest_age_sec": (int(time.time()) - newest) if newest is not None else None,
        "data": data,
    }


@router.get("/api/vdl2/signal", response_model=schemas.Vdl2SignalResponse,
            response_model_exclude_unset=True)
def api_vdl2_signal(
    from_ts: int | None = Query(None, alias="from", ge=0, le=10_000_000_000),
    to_ts: int | None = Query(None, alias="to", ge=0, le=10_000_000_000),
) -> dict:
    """Per-frequency reception quality (avg signal level dBFS + SNR dB) for the
    Metrics page's two per-channel charts, over the picker's [from, to] window.
    **dumpvdl2-only**: vdlm2dec rows carry no `sig_level`, so a vdlm2dec feed (or a
    window with no signal-bearing rows) returns empty `metrics` and the frontend
    hides both charts. Same window handling/cap as /timeseries; not cached (the SPA
    holds a 30 s staleTime)."""
    now = int(time.time())
    if to_ts is None:
        to_ts = now
    if from_ts is None:
        from_ts = to_ts - 86_400
    if to_ts <= from_ts:
        raise HTTPException(400, "to must be greater than from")
    if to_ts - from_ts > _TIMESERIES_MAX_SPAN:
        raise HTTPException(400, "window too large")
    with _vdl2_guard():
        t0 = time.perf_counter()
        result = _compute_signal(from_ts, to_ts)
        elapsed_ms = (time.perf_counter() - t0) * 1000
        if elapsed_ms > 250:
            log.warning("vdl2 signal query slow: %.0f ms", elapsed_ms)
        return result


def _compute_signal(from_ts: int, to_ts: int) -> dict:
    conn = vdl2_db.web_conn()
    bucket = _timeseries_bucket(to_ts - from_ts)

    # samples/newest use the same sig+noise filter as the series below, so the
    # count and freshness describe exactly the rows that feed the two charts (a
    # sig-only row produces no SNR and is excluded everywhere).
    newest = conn.execute(
        "SELECT MAX(ts) AS newest FROM vdl2_messages "
        "WHERE sig_level IS NOT NULL AND noise_level IS NOT NULL"
    ).fetchone()["newest"]
    samples = conn.execute(
        "SELECT COUNT(*) AS n FROM vdl2_messages "
        "WHERE sig_level IS NOT NULL AND noise_level IS NOT NULL AND ts >= ? AND ts < ?",
        (from_ts, to_ts),
    ).fetchone()["n"]

    # Top channels by signal-bearing count; both matrices use this order so the
    # shared `metrics` array indexes signal[i+1] and snr[i+1] alike.
    top = [
        r["f"] for r in conn.execute(
            "SELECT ROUND(freq, 3) AS f, COUNT(*) AS c FROM vdl2_messages "
            "WHERE sig_level IS NOT NULL AND noise_level IS NOT NULL AND freq IS NOT NULL "
            "AND ts >= ? AND ts < ? "
            "GROUP BY f ORDER BY c DESC, f LIMIT ?",
            (from_ts, to_ts, _TIMESERIES_TOP_FREQS),
        ).fetchall()
    ]

    n = max(1, (to_ts - from_ts + bucket - 1) // bucket)
    buckets = [from_ts + i * bucket for i in range(n)]
    n = len(buckets)
    newest_age = (int(time.time()) - newest) if newest is not None else None

    if not top:
        return {
            "bucket_seconds": bucket, "metrics": [], "freqs": [], "samples": samples,
            "newest_ts": newest, "newest_age_sec": newest_age, "signal": [], "snr": [],
        }

    # Empty buckets stay None (a gap in the line) — 0 dBFS is a real, very-strong
    # value, so the rate chart's zero-fill would distort signal/SNR.
    sig_cols = {f: [None] * n for f in top}
    snr_cols = {f: [None] * n for f in top}
    topset = set(top)
    for r in conn.execute(
        "SELECT CAST((ts - ?) / ? AS INT) AS bi, ROUND(freq, 3) AS f, "
        "AVG(sig_level) AS avg_sig, AVG(sig_level - noise_level) AS avg_snr "
        "FROM vdl2_messages "
        "WHERE sig_level IS NOT NULL AND noise_level IS NOT NULL AND freq IS NOT NULL "
        "AND ts >= ? AND ts < ? GROUP BY bi, f",
        (from_ts, bucket, from_ts, to_ts),
    ).fetchall():
        if r["f"] in topset:
            i = r["bi"]
            if 0 <= i < n:
                sig_cols[r["f"]][i] = round(r["avg_sig"], 1)
                snr_cols[r["f"]][i] = round(r["avg_snr"], 1)

    ts_col = [float(b) for b in buckets]
    return {
        "bucket_seconds": bucket,
        "metrics": [_fmt_freq(f) for f in top],
        "freqs": top,
        "samples": samples,
        "newest_ts": newest,
        "newest_age_sec": newest_age,
        "signal": [ts_col] + [sig_cols[f] for f in top],
        "snr": [ts_col] + [snr_cols[f] for f in top],
    }


# Map-overlay caps. Positions are sampled to avoid shipping a huge GeoJSON to the
# map when a chatty position-reporting fleet is in range.
_POSITIONS_CAP = 2000
# Candidates for every label in positions.PRECISE_LABEL_PARSERS (16, 17, 38, 2F, 14, B0, …)
# are over-fetched (then parsed + discarded) so a burst of newer no-fix rows (AUTPOS
# 'N   .    MMMM.MMM', label-17 `------`) can't crowd parseable older precise fixes out of
# the scan before the final cap. Bounded so the scan still terminates.
_POSITIONS_LABEL_SCAN_CAP = 8000
# ADS-C (label B6) rows are rare (~1/day/airframe-pass); the parse reads `raw` JSON, so keep
# the over-fetch modest.
_POSITIONS_ADSC_SCAN_CAP = 2000
# #M1BPOS bodies are a small fraction of the H1-heavy feed; over-fetch within the
# window (then parse + discard non-position rows) so the final cap isn't consumed
# by no-fix rows. Bounded so the scan still terminates.
_POSITIONS_M1BPOS_SCAN_CAP = 8000
# LOT `59,G` ground-telemetry positions (label 36); same over-fetch+parse+discard
# rationale (the label-37 status sub-form shares the prefix and is parsed out).
_POSITIONS_59G_SCAN_CAP = 8000
# H1 position reports (ABS/EB0/SB0 multi-fix, CF FDE/MM, `(POS-`; h1rep.py). A message can
# yield several fixes, so the final merge cap (_POSITIONS_CAP) is applied to points, not rows.
_POSITIONS_H1_SCAN_CAP = 8000
# Candidate SQL for /api/vdl2/positions (map: `_SQL_MAP`) and /api/vdl2/positions/{icao}
# (per flight: `_SQL_FLIGHT`). Built from constants only — the user-supplied hex and window
# are always bound parameters. The scoped variant adds `icao_hex = ?` plus an upper `ts`
# bound so every candidate scan is served by idx_vdl2_icao (icao_hex, ts DESC) and never
# walks 90 days of bodies. Parameter order: [labels...], scope params, cap.
_MAP_SCOPE = "ts >= ?"
_FLIGHT_SCOPE = "icao_hex = ? AND ts >= ? AND ts <= ?"
_ORDER = "ORDER BY ts DESC, id DESC LIMIT ?"
# The planner prefers idx_vdl2_label_ts_id (label=... AND ts range) over idx_vdl2_icao for
# the scoped label/B6/H1 queries, so the scoped variants pin the icao index.
_ICAO_INDEX = "INDEXED BY idx_vdl2_icao"


def _build_position_sql(scoped: bool) -> dict[str, str]:
    scope = _FLIGHT_SCOPE if scoped else _MAP_SCOPE
    src = f"vdl2_messages {_ICAO_INDEX}" if scoped else "vdl2_messages"
    n_labels = len(vdl2_positions.PRECISE_LABEL_PARSERS)   # module constant, never user input
    return {
        "label": (f"SELECT id, icao_hex, ts, label, body FROM {src} "
                  f"WHERE label IN ({','.join('?' * n_labels)}) AND {scope} AND superseded IS NOT 1 {_ORDER}"),
        "coarse": (f"SELECT id, lat, lon, icao_hex, ts, label FROM {src} "
                   f"WHERE lat IS NOT NULL AND lon IS NOT NULL AND {scope} "
                   f"AND superseded IS NOT 1 {_ORDER}"),
        "m1bpos": (f"SELECT id, icao_hex, ts, label, body, sublabel, mfi FROM {src} "
                   f"WHERE {scope} AND superseded IS NOT 1 "
                   f"AND (body LIKE '#M1BPOS%' OR (sublabel = 'M1' AND body LIKE 'POS%')) {_ORDER}"),
        "59g": (f"SELECT id, icao_hex, ts, label, body FROM {src} "
                f"WHERE {scope} AND superseded IS NOT 1 AND body LIKE '59,G,%' {_ORDER}"),
        "adsc": (f"SELECT id, icao_hex, ts, label, raw FROM {src} "
                 f"WHERE label = 'B6' AND {scope} AND superseded IS NOT 1 {_ORDER}"),
        "h1": (f"SELECT id, icao_hex, ts, label, sublabel, body FROM {src} "
               f"WHERE label = 'H1' AND {scope} AND superseded IS NOT 1 AND sublabel IN ('DF','CF') "
               "AND (body LIKE 'ABS%' OR body LIKE 'EB0%' OR body LIKE 'SB0%' OR body LIKE 'FDE%' "
               f"OR body LIKE 'MM%' OR body LIKE '(POS-%') {_ORDER}"),
    }


_SQL_MAP = _build_position_sql(False)
_SQL_FLIGHT = _build_position_sql(True)
# Kept as a name: the map's H1 candidate query (served by idx_vdl2_label_ts_id).
_H1_POSITIONS_SQL = _SQL_MAP["h1"]
# Per-flight endpoint (/api/vdl2/positions/{icao_hex}): final cap, max window, and how far
# outside [since, until] the RECEIVE time of a candidate message may lie (fixes embedded in a
# message are minutes older than it; an embedded fix is at most ~10 min ahead of receive time).
_FLIGHT_POSITIONS_CAP = 2000
_FLIGHT_MAX_WINDOW_SEC = 48 * 3600
_FLIGHT_SCAN_PAD_BEFORE = 600
_FLIGHT_SCAN_PAD_AFTER = 1800
# A fix may be this far past `now` (receiver/aircraft clock skew) before it is dropped.
_POSITIONS_FUTURE_SLACK = 600


def _safe_parse(fn, *args):
    """Run one query-time parser on one row. Radio bodies are untrusted: a parser bug
    on a single malformed body must drop that row, never 500 the whole positions
    response (review 2026-11-23). Logged at debug, like other bad-input paths."""
    try:
        return fn(*args)
    except (ValueError, TypeError, OverflowError, IndexError, KeyError, AttributeError) as exc:
        log.debug("vdl2 positions: %s skipped a row: %r", getattr(fn, "__name__", fn), exc)
        return None


@router.get("/api/vdl2/active", response_model=schemas.Vdl2ActiveResponse,
            response_model_exclude_unset=True)
def api_vdl2_active(minutes: int = Query(10, ge=1, le=120)) -> dict:
    """ICAO hexes that transmitted ACARS in the last `minutes` minutes. Drives
    the map's optional 'transmitting ACARS now' marker badge — fetched only when
    the overlay toggle is on; the live snapshot path is never touched. Cached ~30 s."""
    cached = cache._get_cache(f"vdl2-active-{minutes}")
    if cached is not None:
        return cached
    with _vdl2_guard():
        conn = vdl2_db.web_conn()
        cutoff = int(time.time()) - minutes * 60
        rows = conn.execute(
            "SELECT DISTINCT icao_hex FROM vdl2_messages "
            "WHERE ts >= ? AND icao_hex IS NOT NULL",
            (cutoff,),
        ).fetchall()
        hexes = [r["icao_hex"] for r in rows]
        out = {"icao_hex": hexes, "count": len(hexes)}
        cache._set_cache(f"vdl2-active-{minutes}", out)
        return out


@router.get("/api/vdl2/positions", response_model=schemas.Vdl2PositionsResponse,
            response_model_exclude_unset=True)
def api_vdl2_positions(minutes: int = Query(60, ge=1, le=1440)) -> dict:
    """VDL2-derived positions from the last `minutes` minutes, for the optional
    map overlay. Precise sources preferred (each validated against ADS-B tracks of the
    same airframe): ACARS bodies by label (16 AUTPOS and the label-16-style group, 17,
    38, 2F, 14, B0 AFN logon, 83, 15, 80 — see `positions.PRECISE_LABEL_PARSERS`),
    H1 position reports (`h1rep`: ABS/EB0/SB0 multi-fix, CF FDE/MM, `(POS-`), `#M1BPOS`
    (Honeywell FMS; dumpvdl2 rows matched via `sublabel`), LOT `59,G`, and ADS-C
    (label B6, decoded `basic_report` in `raw`). The lat/lon columns hold only
    **coarse** (~0.1°) VDL2 XID link-frame fixes used as a fallback (vdlm2dec and
    dumpvdl2 alike). Each point carries `precise` and `source`; the newer sources may add
    `alt`/`temp_c`/`wind_dir`/`wind_kt`. One ABS message can yield several points (each with
    its own fix time). Sparse on an H1-dominated feed. Capped + cached ~30 s."""
    cached = cache._get_cache(f"vdl2-positions-{minutes}")
    if cached is not None:
        return cached
    with _vdl2_guard():
        out = _compute_positions(minutes)
        cache._set_cache(f"vdl2-positions-{minutes}", out)
        return out


@router.get("/api/vdl2/positions/{icao_hex}", response_model=schemas.Vdl2PositionsResponse,
            response_model_exclude_unset=True)
def api_vdl2_flight_positions(
    icao_hex: str,
    since: int = Query(..., ge=0, le=10_000_000_000),
    until: int = Query(..., ge=0, le=10_000_000_000),
) -> dict:
    """VDL2-derived positions of ONE airframe over a flight window (`since` < `until`, at most
    48 h), oldest first, for the per-flight route overlay. Same sources, merge rules and point
    shape as `/api/vdl2/positions`; each point's own `ts` (the embedded fix time where the format
    has one) lies in `[since, until]`. Every candidate query is scoped by `icao_hex` + the time
    window (idx_vdl2_icao). Not cached. Capped at 2000 points (the newest are kept)."""
    hexv = _deps._parse_icao_path(icao_hex)
    if until <= since:
        raise HTTPException(422, "until must be greater than since")
    if until - since > _FLIGHT_MAX_WINDOW_SEC:
        raise HTTPException(422, "window must not exceed 48 hours")
    with _vdl2_guard():
        return _compute_flight_positions(hexv, since, until)


def _compute_positions(minutes: int) -> dict:
    """Map overlay payload: the last `minutes` minutes, all airframes, newest first, capped at
    `_POSITIONS_CAP` (see :func:`_gather_positions` for the sources and merge rules)."""
    now = int(time.time())
    points = _gather_positions(now - minutes * 60, now + _POSITIONS_FUTURE_SLACK, None)
    points.sort(key=lambda p: (p["ts"] or 0, p["_id"]), reverse=True)
    points = points[:_POSITIONS_CAP]
    for p in points:
        del p["_id"]   # internal merge key — not part of the public Vdl2Position contract
    return {"points": points, "count": len(points)}


def _compute_flight_positions(icao_hex: str, since: int, until: int) -> dict:
    """Per-flight payload: one airframe, fixes whose own ts lies in [since, until], oldest first
    (route order), at most `_FLIGHT_POSITIONS_CAP` (the newest ones when more exist)."""
    points = _gather_positions(since, until, icao_hex)
    points.sort(key=lambda p: (p["ts"] or 0, p["_id"]), reverse=True)
    points = points[:_FLIGHT_POSITIONS_CAP]
    points.reverse()
    for p in points:
        del p["_id"]
    return {"points": points, "count": len(points)}


def _gather_positions(lo: int, hi: int, icao: str | None) -> list[dict]:
    """Six candidate queries merged in Python (a single OR query full-scans). The
    label (`label IN (…)` over `positions.PRECISE_LABEL_PARSERS`), H1 (`label = 'H1'`),
    ADS-C (`label = 'B6'`) and coarse queries are index-served (idx_vdl2_label_ts_id /
    idx_vdl2_pos_ts_id) — the multi-value `IN` probes each label then sorts the merged rows
    in a temp B-tree before the LIMIT, cheap at the observed volume (~40 rows/day across these
    labels); the `#M1BPOS` and `59,G` queries are time-window-bounded row scans (idx_vdl2_ts
    bounds `ts >=`, then a `body LIKE` filter), capped so they still terminate. The `#M1BPOS`
    query also matches dumpvdl2 rows (`sublabel = 'M1'`, body `POS…` — libacars stripped the
    prefix), re-prefixed via `normalize.acars_text` before parsing. Precise fixes are parsed from
    the per-label bodies, H1 position reports, `#M1BPOS`, LOT `59,G` bodies and ADS-C `raw` JSON
    (so a coordinate-looking body on any other row can't masquerade as precise); coarse XID
    column fixes are the fallback. Every point carries `source` (`label`, `m1bpos`, `59g`,
    `adsc`, `xid`, `h1-abs`, `h1-cf`, `h1-pos`). A label parser may supply the fix's own
    `ts`/`alt`; an H1 message can yield several points (`_id` shared). Embedded-time fixes must
    lie in the window `lo <= ts <= hi`. Independent caps + over-fetched scans + the callers'
    final merge/cap so a burst of no-fix rows can't starve valid coarse OR older precise points.

    `icao=None` is the map scan (`ts >= lo`, `lo`/`hi` = window start / now + slack). With an
    `icao` every query is scoped to that airframe and to receive times in
    `[lo - _FLIGHT_SCAN_PAD_BEFORE, hi + _FLIGHT_SCAN_PAD_AFTER]` (a message can carry fixes
    from minutes before its receive time and a fix is at most ~10 min ahead of it), served by
    idx_vdl2_icao; every resulting point's own `ts` is then filtered into `[lo, hi]`.
    Returns unsorted points carrying the internal `_id` merge key."""
    conn = vdl2_db.web_conn()
    if icao is None:
        sql, scope = _SQL_MAP, (lo,)
    else:
        sql = _SQL_FLIGHT
        scope = (icao, lo - _FLIGHT_SCAN_PAD_BEFORE, hi + _FLIGHT_SCAN_PAD_AFTER)

    labels = list(vdl2_positions.PRECISE_LABEL_PARSERS)
    label_rows = conn.execute(sql["label"], (*labels, *scope, _POSITIONS_LABEL_SCAN_CAP)).fetchall()
    coarse_rows = conn.execute(sql["coarse"], (*scope, _POSITIONS_CAP)).fetchall()
    m1bpos_rows = conn.execute(sql["m1bpos"], (*scope, _POSITIONS_M1BPOS_SCAN_CAP)).fetchall()
    g59_rows = conn.execute(sql["59g"], (*scope, _POSITIONS_59G_SCAN_CAP)).fetchall()
    adsc_rows = conn.execute(sql["adsc"], (*scope, _POSITIONS_ADSC_SCAN_CAP)).fetchall()
    h1_rows = conn.execute(sql["h1"], (*scope, _POSITIONS_H1_SCAN_CAP)).fetchall()
    scoped = icao is not None

    def _point(r, lat, lon, precise, source, extra=None) -> dict:
        # `_id` is an internal merge/sort key, stripped before the response. `extra` may
        # override `ts` (a fix's own time) and add alt/temp_c/wind_dir/wind_kt/track/gs/vs.
        p = {
            "_id": r["id"], "lat": lat, "lon": lon, "icao_hex": r["icao_hex"],
            "ts": r["ts"], "label": r["label"], "precise": precise, "source": source,
        }
        if extra:
            p.update(extra)
        return p

    def _outside(ts) -> bool:
        # Per-flight points must lie in [since, until] whatever their source; the map keeps its
        # historical behaviour (only embedded fix times are range-checked).
        return not lo <= ts <= hi

    points: list[dict] = []
    seen: set[int] = set()
    for r in label_rows:
        parsed = _safe_parse(vdl2_positions.parse_by_label, r["label"], r["body"], r["ts"])
        if parsed is None:
            continue   # no-fix body (e.g. AUTPOS blank marker, label-17 `------`) — discarded, no cap consumed
        extra = {k: parsed[k] for k in ("ts", "alt") if k in parsed}
        if _outside(extra.get("ts", r["ts"])) and ("ts" in extra or scoped):
            continue   # fix time outside the window (own ts, not the receive time)
        seen.add(r["id"])
        points.append(_point(r, parsed["lat"], parsed["lon"], True, "label", extra))
    for r in m1bpos_rows:
        parsed = _safe_parse(
            m1bpos.parse_position, normalize.acars_text(r["body"], r["sublabel"], r["mfi"]))
        if parsed is None:
            continue   # non-position #M1BPOS body — discarded (does not consume the final cap)
        if r["id"] in seen or (scoped and _outside(r["ts"])):
            continue
        seen.add(r["id"])
        points.append(_point(r, parsed["lat"], parsed["lon"], True, "m1bpos"))
    for r in g59_rows:
        parsed = _safe_parse(vdl2_positions.parse_59g, r["body"])
        if parsed is None:
            continue   # non-position 59,G (label-37 status) — discarded, no cap consumed
        if r["id"] in seen or (scoped and _outside(r["ts"])):
            continue
        seen.add(r["id"])
        points.append(_point(r, parsed["lat"], parsed["lon"], True, "59g"))
    for r in adsc_rows:
        parsed = _safe_parse(adsc.parse_basic_report, r["raw"])
        if parsed is None:
            continue   # no basic_report tag / truncated raw — discarded, no cap consumed
        if r["id"] in seen or (scoped and _outside(r["ts"])):
            continue
        seen.add(r["id"])
        # earth_ref_data (same report): attach only the valid fields
        motion = _safe_parse(adsc.parse_earth_ref, r["raw"]) or {}
        extra = {k: v for k, v in motion.items() if v is not None}
        points.append(_point(r, parsed["lat"], parsed["lon"], True, "adsc", extra))
    for r in h1_rows:
        if r["id"] in seen:
            continue
        fixes = [f for f in (_safe_parse(h1rep.parse_positions, r["sublabel"], r["body"], r["ts"]) or [])
                 if lo <= f["ts"] <= hi]
        if not fixes:
            continue   # no fix (or all outside the window) — discarded, no cap consumed
        seen.add(r["id"])   # only after ALL of the message's fixes are emitted
        for f in fixes:
            extra = {k: v for k, v in f.items() if k not in ("lat", "lon", "source")}
            points.append(_point(r, f["lat"], f["lon"], True, f["source"], extra))
    for r in coarse_rows:
        if r["id"] in seen or (scoped and _outside(r["ts"])):
            continue   # same row already emitted as a precise fix
        points.append(_point(r, r["lat"], r["lon"], False, "xid"))
    return points
