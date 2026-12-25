"""VDL2 message store — a SEPARATE SQLite database (``RSBS_VDL2_DB_PATH``).

Deliberately independent of ``database.py`` (the core ``history.db`` and its
SCHEMA_VERSION machinery). This module owns its own connection helper, schema,
and tiny migration via ``PRAGMA user_version`` so the two databases can never
collide or drift. The core schema is never touched by this feature.

Full-text search uses an FTS5 external-content table over the message body.
FTS5 ships in standard Debian/Ubuntu SQLite, but the Pi's SQLite build (3.45)
is older than a typical dev machine's and may lack FTS5, so ``fts5_available()``
probes at schema-build time and the schema/API degrade to ``LIKE`` if absent.
"""
from __future__ import annotations

import os
import pathlib
import sqlite3
import threading
import time

from .. import config

VDL2_SCHEMA_VERSION = 1

# Insert column order — single source of truth shared by the collector's
# insert path and the tests. ``id`` (rowid alias) is auto-assigned.
COLUMNS = (
    "ts", "icao_hex", "registration", "flight", "label", "mode",
    "block_id", "ack", "msgno", "freq", "station_id", "toaddr", "dsta",
    "lat", "lon", "alt", "epu", "app_name", "app_ver", "body", "raw", "decoder",
    "sig_level", "noise_level", "sublabel", "mfi", "more", "superseded",
)

_DDL_MESSAGES = """
CREATE TABLE IF NOT EXISTS vdl2_messages (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ts           INTEGER NOT NULL,          -- epoch seconds (UTC)
    icao_hex     TEXT,                      -- 24-bit Mode-S address, lowercase; joins core flights.icao_hex
    registration TEXT,
    flight       TEXT,                      -- callsign / flight id
    label        TEXT,                      -- 2-char ACARS message label (or 'CPDLC' for ATN frames)
    mode         TEXT,
    block_id     TEXT,
    ack          TEXT,
    msgno        TEXT,
    freq         REAL,                      -- MHz
    station_id   TEXT,
    toaddr       TEXT,
    dsta         TEXT,                      -- destination (ICAO/IATA as decoded)
    lat          REAL,
    lon          REAL,
    alt          INTEGER,
    epu          REAL,
    app_name     TEXT,
    app_ver      TEXT,
    body         TEXT,                      -- decoded message text (capped at ingest)
    raw          TEXT,                      -- full decoder JSON, verbatim (fidelity / re-parse)
    decoder      TEXT,                      -- which decoder produced it
    sig_level    REAL,                      -- dumpvdl2 per-frame signal level (dBFS); NULL on vdlm2dec
    noise_level  REAL,                      -- dumpvdl2 per-frame noise floor (dBFS); NULL on vdlm2dec
    sublabel     TEXT,                      -- H1 sublabel libacars stripped from the body (e.g. 'M1'); NULL on vdlm2dec
    mfi          TEXT,                      -- H1 message function id stripped from the body (e.g. 'B0'); usually NULL
    more         INTEGER,                   -- dumpvdl2 acars.more: 1 = more blocks follow, 0 = final/only block; NULL on non-ACARS rows + vdlm2dec
    superseded   INTEGER                    -- 1 = a later final block of the same message carries this row's text in full (hidden by default); else NULL
);
"""

# Indexes are created by migrate() (idempotent, run on every open) so additions
# reach already-created DBs without a user_version bump. The feed orders by
# `id DESC` with label/hex/reg filters → `(col, id DESC)` indexes; the
# flight-panel per-aircraft query filters icao + ts window → `(icao_hex, ts)`.
_DDL_INDEXES = """
-- Drop the superseded positions index (replaced by idx_vdl2_pos_ts_id below) so
-- a DB that already built it doesn't keep a dead, write-amplifying index.
DROP INDEX IF EXISTS idx_vdl2_pos;
CREATE INDEX IF NOT EXISTS idx_vdl2_ts       ON vdl2_messages(ts DESC);
CREATE INDEX IF NOT EXISTS idx_vdl2_icao     ON vdl2_messages(icao_hex, ts DESC);
CREATE INDEX IF NOT EXISTS idx_vdl2_label_id ON vdl2_messages(label, id DESC);
CREATE INDEX IF NOT EXISTS idx_vdl2_icao_id  ON vdl2_messages(icao_hex, id DESC);
CREATE INDEX IF NOT EXISTS idx_vdl2_reg_id   ON vdl2_messages(registration COLLATE NOCASE, id DESC);
-- Map positions overlay (/api/vdl2/positions) runs six candidate queries; the
-- label (`IN`), H1 (`label = 'H1'`), ADS-C (`label = 'B6'`) and coarse lat/lon
-- ones are index-served (the `#M1BPOS` / `59,G` ones are time-bounded
-- `body LIKE` scans), each ordered
-- by (ts DESC, id DESC). These cover them; a single OR query would full-scan.
CREATE INDEX IF NOT EXISTS idx_vdl2_label_ts_id ON vdl2_messages(label, ts DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_vdl2_pos_ts_id   ON vdl2_messages(ts DESC, id DESC) WHERE lat IS NOT NULL AND lon IS NOT NULL;
"""

# Covering indexes for the Stats card's top-labels (`label`, `COUNT(DISTINCT
# icao_hex)`) and top-airlines (`substr(flight,1,2)`) aggregates: without them the
# first is a table-row lookup per message and the second a full table scan (143-222 s
# cold on the Pi's USB disk). Deliberately NOT in _DDL_INDEXES: building them reads the
# whole table (a ~660 MB scan on the Pi), and migrate() runs on web startup, on every
# new web thread and in the collector BEFORE READY=1 (TimeoutStartSec=120). The
# collector's prune thread builds them right after its startup prune via build_heavy_indexes().
# Until they exist the stats queries still work, just slowly (and are cached).
_DDL_HEAVY_INDEXES = """
CREATE INDEX IF NOT EXISTS idx_vdl2_label_icao ON vdl2_messages(label, icao_hex);
CREATE INDEX IF NOT EXISTS idx_vdl2_flight     ON vdl2_messages(flight);
"""

# The update trigger fires on body changes only (FTS indexes just `body`), so
# non-body backfill UPDATEs (e.g. sublabel/mfi) skip FTS reindexing. One constant
# feeds both _DDL_FTS and the migrate() upgrade of legacy `AFTER UPDATE` triggers.
_DDL_FTS_UPDATE_TRIGGER = """
CREATE TRIGGER IF NOT EXISTS vdl2_au AFTER UPDATE OF body ON vdl2_messages BEGIN
    INSERT INTO vdl2_fts(vdl2_fts, rowid, body) VALUES ('delete', old.id, old.body);
    INSERT INTO vdl2_fts(rowid, body) VALUES (new.id, new.body);
END;
"""

# External-content FTS5 over body. Triggers keep it in sync; the delete/update
# triggers use the special 'delete' command form required for external-content
# tables so retention DELETEs don't leave orphaned FTS rows.
_DDL_FTS = """
CREATE VIRTUAL TABLE IF NOT EXISTS vdl2_fts
    USING fts5(body, content='vdl2_messages', content_rowid='id');
CREATE TRIGGER IF NOT EXISTS vdl2_ai AFTER INSERT ON vdl2_messages BEGIN
    INSERT INTO vdl2_fts(rowid, body) VALUES (new.id, new.body);
END;
CREATE TRIGGER IF NOT EXISTS vdl2_ad AFTER DELETE ON vdl2_messages BEGIN
    INSERT INTO vdl2_fts(vdl2_fts, rowid, body) VALUES ('delete', old.id, old.body);
END;
""" + _DDL_FTS_UPDATE_TRIGGER


def connect(path: str | None = None, *, create: bool = True) -> sqlite3.Connection:
    """Open a WAL connection to the VDL2 DB. Mirrors the core pragma set
    (database.connect) minus foreign_keys (this schema has none).

    ``create=False`` (the web process) opens the existing file read-write via a
    ``mode=rw`` URI and raises ``sqlite3.OperationalError`` if it is missing, so a
    deleted ``vdl2.db`` is never silently recreated empty by a reader. The ingest
    service and offline scripts keep the default and own file creation."""
    target = path or config.VDL2_DB_PATH
    if create:
        conn = sqlite3.connect(target, check_same_thread=False)
    else:
        uri = pathlib.Path(os.path.abspath(target)).as_uri() + "?mode=rw"
        conn = sqlite3.connect(uri, check_same_thread=False, uri=True)
    conn.row_factory = sqlite3.Row
    conn.executescript(
        "PRAGMA journal_mode = WAL;"
        # synchronous=NORMAL (same as core history.db default): VDL2 is lossy
        # best-effort SDR data — on power loss WAL+NORMAL can drop only the last
        # few committed messages (never corruption), an acceptable trade for
        # avoiding an fsync per commit on the Pi.
        "PRAGMA synchronous  = NORMAL;"
        "PRAGMA busy_timeout = 30000;"
        "PRAGMA cache_size   = -16384;"
        "PRAGMA wal_autocheckpoint = 1000;"
        # Bound PRAGMA optimize: before SQLite 3.46 (the Pi runs 3.45) it can run an
        # unbounded ANALYZE of the whole table while holding the write lock. Same
        # cap as the core DB (database._build_positions_indexes).
        "PRAGMA analysis_limit = 1000;"
    )
    return conn


def build_heavy_indexes(conn: sqlite3.Connection) -> None:
    """Create the slow-to-build stats indexes (:data:`_DDL_HEAVY_INDEXES`).
    Idempotent (``IF NOT EXISTS``); a no-op once built. Takes the write lock for the
    duration of each ``CREATE INDEX``, so call it from the collector's background
    thread on its own connection — never from migrate()/a request path."""
    conn.executescript(_DDL_HEAVY_INDEXES)
    conn.execute("PRAGMA optimize")


def fts5_available(conn: sqlite3.Connection) -> bool:
    """True if this SQLite build has FTS5 (probe a throwaway temp table)."""
    try:
        conn.execute("CREATE VIRTUAL TABLE temp.__vdl2_fts_probe USING fts5(x)")
        conn.execute("DROP TABLE temp.__vdl2_fts_probe")
        return True
    except sqlite3.OperationalError:
        return False


def has_fts(conn: sqlite3.Connection) -> bool:
    """True if the FTS index exists in this DB (built when FTS5 is available)."""
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='vdl2_fts'"
    ).fetchone()
    return row is not None


def ensure_schema(conn: sqlite3.Connection, *, build_fts: bool = True) -> None:
    """Create the VDL2 base table (version-gated) then run the idempotent
    `migrate()`. Safe to call concurrently from web + ingest (IF NOT EXISTS +
    a version guard). ``build_fts=False`` (web path) skips the only potentially
    slow step — a populated FTS rebuild — leaving that to the collector."""
    ver = conn.execute("PRAGMA user_version").fetchone()[0]
    if ver < VDL2_SCHEMA_VERSION:
        conn.executescript(_DDL_MESSAGES)
        conn.execute(f"PRAGMA user_version = {VDL2_SCHEMA_VERSION}")
        conn.commit()
    migrate(conn, build_fts=build_fts)


# Columns added after the initial release reach already-created DBs through
# migrate() (idempotent, like the indexes — NOT gated by user_version). ALTER ADD
# COLUMN with no default is O(1) metadata-only in SQLite, so it's cheap on every
# open; the PRAGMA check skips it once present.
_ADDED_COLUMNS = (
    ("sig_level", "REAL"), ("noise_level", "REAL"),
    ("sublabel", "TEXT"), ("mfi", "TEXT"),
    ("more", "INTEGER"), ("superseded", "INTEGER"),
)


def _add_missing_columns(conn: sqlite3.Connection) -> None:
    """Add any post-release columns absent from this DB. Race-safe: the collector
    and every web reader thread run migrate() on first open, and ALTER takes a
    write lock — so a second connection can read 'absent', block on the first's
    lock, then have its ALTER raise 'duplicate column name' once the first commits.
    The try/except treats that as already-present (SQLite has no ADD COLUMN IF NOT
    EXISTS)."""
    have = {r[1] for r in conn.execute("PRAGMA table_info(vdl2_messages)")}
    for name, decl in _ADDED_COLUMNS:
        if name not in have:
            try:
                conn.execute(f"ALTER TABLE vdl2_messages ADD COLUMN {name} {decl}")
            except sqlite3.OperationalError:
                pass  # lost the add race to another connection — column now exists


def _upgrade_fts_update_trigger(conn: sqlite3.Connection) -> None:
    """Replace a legacy ``AFTER UPDATE`` vdl2_au trigger with the body-only form.
    Idempotent; DROP + CREATE run in one write transaction (no window without an
    update trigger), and a concurrent opener that already swapped it just
    re-creates the same definition."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='vdl2_au'"
    ).fetchone()
    if row is None or "update of body" in (row[0] or "").lower():
        return
    conn.executescript(
        "BEGIN IMMEDIATE; DROP TRIGGER IF EXISTS vdl2_au;"
        + _DDL_FTS_UPDATE_TRIGGER + "COMMIT;"
    )


def migrate(conn: sqlite3.Connection, *, build_fts: bool = True) -> None:
    """Idempotent upgrades NOT gated by user_version, so they reach already-created
    DBs: add any missing columns, create any missing indexes, and create FTS if
    FTS5 is available but the index is absent.

    The only slow case is the FTS *rebuild* that populates the index from existing
    rows (the "DB created on a no-FTS build, reopened with FTS5" skew). That scan
    takes a write lock, so it's gated on ``build_fts`` — the collector (writer)
    runs it; the web path passes ``build_fts=False`` and, when rows already exist,
    leaves FTS absent so search falls back to LIKE instead of MATCHing a
    half-populated index (which would silently miss old rows).

    ``build_fts=True`` (writer only) also swaps a legacy ``AFTER UPDATE`` FTS
    trigger for ``AFTER UPDATE OF body``, so non-body UPDATEs skip reindexing;
    web threads never run that DDL."""
    _add_missing_columns(conn)
    conn.executescript(_DDL_INDEXES)
    if fts5_available(conn) and not has_fts(conn):
        has_rows = conn.execute("SELECT 1 FROM vdl2_messages LIMIT 1").fetchone() is not None
        if build_fts or not has_rows:
            conn.executescript(_DDL_FTS)
            if has_rows:
                conn.execute("INSERT INTO vdl2_fts(vdl2_fts) VALUES('rebuild')")
    if build_fts and has_fts(conn):
        _upgrade_fts_update_trigger(conn)
    conn.commit()


def insert_messages(conn: sqlite3.Connection, records: list[dict]) -> int:
    """Insert normalized records (dicts keyed by COLUMNS). Returns the count."""
    if not records:
        return 0
    placeholders = ", ".join("?" * len(COLUMNS))
    sql = f"INSERT INTO vdl2_messages ({', '.join(COLUMNS)}) VALUES ({placeholders})"
    conn.executemany(sql, [tuple(r.get(c) for c in COLUMNS) for r in records])
    return len(records)


# A final block follows its fragments within seconds (observed median 3 s, p99 23 s,
# max 121 s on 90 days of data); the window comfortably covers that.
SUPERSEDE_WINDOW_SEC = 300
# Bodies shorter than this are never hidden: containment of a short scrap in a long
# final could be accidental. No genuine fragment in the observed data was shorter.
SUPERSEDE_MIN_BODY = 20


def mark_superseded(conn: sqlite3.Connection, records: list[dict]) -> int:
    """Flag earlier block rows of a multi-block ACARS message as ``superseded``.

    dumpvdl2 stores every in-progress block (``more = 1``) as its own row; when
    libacars reassembly succeeds the final block (``more = 0``) carries the FULL text,
    so those earlier rows are duplicates. For each final-block record in ``records``
    (``more == 0`` with ``icao_hex``/``label``/``msgno``/``body``/``ts`` all set) this
    marks rows of the same ``(icao_hex, label, msgno)`` within the preceding
    ``SUPERSEDE_WINDOW_SEC`` whose body is wholly contained in the final text.
    Mark-and-hide, never delete; fragments with no complete copy stay unmarked.
    Idempotent (``superseded IS NULL`` guard) and index-served by ``idx_vdl2_icao``;
    FTS is untouched (its trigger fires on ``UPDATE OF body``). Runs in the caller's
    transaction. Returns the number of rows newly marked."""
    total = 0
    for r in records:
        if r.get("more") != 0:
            continue
        icao, label, msgno, body, ts = (
            r.get("icao_hex"), r.get("label"), r.get("msgno"), r.get("body"), r.get("ts"))
        if not (icao and label and msgno and body and ts):
            continue
        cur = conn.execute(
            "UPDATE vdl2_messages SET superseded = 1 "
            "WHERE icao_hex = ? AND ts BETWEEN ? - ? AND ? "
            "AND label = ? AND msgno = ? AND more = 1 AND superseded IS NULL "
            "AND body IS NOT NULL AND length(body) >= ? AND instr(?, body) > 0",
            (icao, ts, SUPERSEDE_WINDOW_SEC, ts, label, msgno, SUPERSEDE_MIN_BODY, body),
        )
        total += cur.rowcount
    return total


def prune(
    conn: sqlite3.Connection, retention_days: int, *, now: int | None = None, batch: int = 5000
) -> int:
    """Delete messages older than ``retention_days`` in bounded batches. 0 = keep
    forever. Returns the total rows removed. FTS stays in sync via the triggers.

    Batched (commit per batch) so the first big retention run on a large DB can't
    hold the write lock long enough to starve the ingest writer — the per-row FTS
    delete trigger amplifies the work, so one unbounded DELETE could block for
    seconds. (`DELETE ... LIMIT` isn't available on stock SQLite, hence the
    `id IN (SELECT ... LIMIT)` form.)"""
    if retention_days <= 0:
        return 0
    cutoff = (now if now is not None else int(time.time())) - retention_days * 86400
    total = 0
    while True:
        cur = conn.execute(
            "DELETE FROM vdl2_messages WHERE id IN "
            "(SELECT id FROM vdl2_messages WHERE ts < ? ORDER BY ts LIMIT ?)",
            (cutoff, batch),
        )
        conn.commit()
        total += cur.rowcount
        if cur.rowcount < batch:
            return total


# ---------------------------------------------------------------------------
# Web-side per-thread reader connection. Mirrors api/_deps.py: tests inject an
# in-memory connection by setting ``_conn`` directly; production opens one
# WAL connection per thread, lazily.
# ---------------------------------------------------------------------------
_conn: sqlite3.Connection | None = None   # test override; None in production
_thread_local = threading.local()
# Registry of per-thread web connections so the web lifespan can close them all
# on shutdown (a thread can't reach another thread's thread-local). Guarded by a
# lock since connections are created on uvicorn threadpool threads. The owner
# thread is kept too: the pool ends idle threads, and only this list would hold
# their connections open.
_web_conns: list[tuple[threading.Thread, sqlite3.Connection]] = []
_web_conns_lock = threading.Lock()


def web_conn() -> sqlite3.Connection:
    if _conn is not None:
        return _conn
    c = getattr(_thread_local, "conn", None)
    if c is None:
        c = connect(create=False)           # the web process never creates vdl2.db
        ensure_schema(c, build_fts=False)   # never run a slow FTS rebuild on a web thread
        _thread_local.conn = c
        with _web_conns_lock:
            dead = [e for e in _web_conns if not e[0].is_alive()]
            _web_conns[:] = [e for e in _web_conns if e not in dead]
            _web_conns.append((threading.current_thread(), c))
        _close_quietly([old for _, old in dead])
    return c


def _close_quietly(conns: list[sqlite3.Connection]) -> None:
    for c in conns:
        try:
            c.close()
        except sqlite3.Error:
            pass


def close_all_web_conns() -> None:
    """Close every web reader connection (called from the web lifespan shutdown)
    so connections are released cleanly and attach state can't persist stale
    across a runtime DB change. Best-effort; ignores already-closed conns."""
    with _web_conns_lock:
        conns, _web_conns[:] = [c for _, c in _web_conns], []
    _close_quietly(conns)
