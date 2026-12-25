"""A2612-57 / 78: Stats and Gallery work per aircraft, not per flight.

The flags / country SQL is an ICAO-range CASE of several KB. Running it for
every flight took the gallery to 29 s on the Pi. The cost tests count SQLite VM
steps, so they do not depend on the speed of the machine.
"""

import os
import random
from collections import Counter, defaultdict

import pytest

from readsbstats import cache, config, database, icao_ranges
from readsbstats.api import _deps, aircraft, stats

NOW = 1_790_000_000
AIRCRAFT = ("3c1111", "ae0001", "4b2222", "000042", "a0b1c2")
FLIGHTS_PER_AIRCRAFT = 400
RANGE = (NOW - 90 * 86400, NOW)


@pytest.fixture
def conn(monkeypatch):
    c = database.connect(":memory:")
    c.executescript(database.DDL)
    database._migrate(c)
    c.executemany(
        "INSERT INTO flights (icao_hex, callsign, aircraft_type, first_seen, last_seen,"
        " total_positions, adsb_positions) VALUES (?,?,?,?,?,1,1)",
        [(icao, "DLH123", "A320", NOW - 3600 * i - n, NOW - 3600 * i)
         for n, icao in enumerate(AIRCRAFT) for i in range(1, FLIGHTS_PER_AIRCRAFT + 1)],
    )
    c.execute("INSERT INTO aircraft_db (icao_hex, flags) VALUES ('ae0001', 1)")
    c.commit()
    monkeypatch.setattr(_deps, "_db", c)
    cache._cache.clear()
    yield c
    cache._cache.clear()
    c.close()


def _steps_per_flight(conn, fn):
    """VM steps of ``fn`` divided by the number of flights."""
    ticks = []
    conn.set_progress_handler(lambda: ticks.append(1), 100)
    try:
        fn()
    finally:
        conn.set_progress_handler(None, 0)
    return len(ticks) * 100 / (len(AIRCRAFT) * FLIGHTS_PER_AIRCRAFT)


def _ctx(filtered, window=RANGE):  # what _compute_stats_sync builds
    lo, hi = window
    w = "first_seen >= ? AND first_seen < ?"
    return stats._StatsCtx(
        filtered=filtered,
        fw=f"WHERE {w}" if filtered else "",
        fjw="WHERE f.first_seen >= ? AND f.first_seen < ?" if filtered else "",
        fjwa="AND f.first_seen >= ? AND f.first_seen < ?" if filtered else "",
        fp=window if filtered else (), ts_lo=lo, ts_hi=hi,
        cutoff_24h=NOW - 86400, cutoff_30d=NOW - 30 * 86400)


# Before the change: flags 1900, countries 600, types 58, gallery 600-2200.
@pytest.mark.parametrize("filtered", [False, True])
@pytest.mark.parametrize("section, limit", [
    ("_stats_flags", 60), ("_stats_top_countries", 60), ("_stats_top_aircraft_types", 30)])
def test_stats_section_cost_per_flight(conn, section, limit, filtered):
    ctx = _ctx(filtered)
    assert _steps_per_flight(conn, lambda: getattr(stats, section)(conn, ctx)) < limit


@pytest.mark.parametrize("offset", [0, 5000])   # 5000: the beyond-end count query
@pytest.mark.parametrize("branch", ["all", "military", "interesting", "anonymous"])
def test_gallery_cost_per_flight(conn, branch, offset):
    assert _steps_per_flight(conn, lambda: aircraft._compute_flagged(
        branch, "last_seen", "DESC", 50, offset)) < 100


class TestLifetimeBlock:
    """A range reuses the lifetime totals of the prewarmed all-time payload."""

    def _lifetime_queries(self, conn, fn):
        seen = []
        conn.set_trace_callback(seen.append)
        try:
            result = fn()
        finally:
            conn.set_trace_callback(None)
        # The lifetime aggregation is the only one over all flights.
        return result, [q for q in seen if "alt_0_1k" in q and "WHERE first_seen" not in q]

    def test_range_uses_the_cached_all_time_payload(self, conn, monkeypatch, tmp_path):
        cold, queries = self._lifetime_queries(
            conn, lambda: stats._compute_stats_sync(*RANGE))
        assert len(queries) == 1
        cache._set_cache("stats", stats._compute_stats_sync(None, None))
        db_file = tmp_path / "history.db"
        db_file.write_bytes(b"x" * 1234)
        monkeypatch.setattr(config, "DB_PATH", os.fspath(db_file))
        warm, queries = self._lifetime_queries(
            conn, lambda: stats._compute_stats_sync(*RANGE))
        assert queries == []
        # Same totals; the size is read again, not taken from the cache.
        assert warm["lifetime"] == {**cold["lifetime"], "db_size_bytes": 1234}
        assert warm["total_flights"] == cold["total_flights"]

    def test_all_time_payload_never_uses_its_own_cached_lifetime(self, conn):
        # Otherwise the hourly prewarm would copy the old totals for ever.
        cache._set_cache("stats", stats._compute_stats_sync(None, None))
        conn.execute("INSERT INTO flights (icao_hex, first_seen, last_seen) VALUES ('abcdef', ?, ?)",
                     (NOW, NOW))
        fresh = stats._compute_stats_sync(None, None)
        assert fresh["lifetime"]["total_flights"] == fresh["total_flights"]
        assert fresh["total_flights"] == len(AIRCRAFT) * FLIGHTS_PER_AIRCRAFT + 1


def test_live_counters_do_not_depend_on_the_range(conn, monkeypatch):
    class Clock:
        @staticmethod
        def time():
            return NOW
    monkeypatch.setattr(stats, "time", Clock)
    everything, ranged = (stats._compute_stats_sync(*w) for w in ((None, None), RANGE))
    assert ranged["trends"]["flights_7d_prev"] > 0
    for key in ("flights_last_24h", "flights_last_7d", "trends"):
        assert ranged[key] == everything[key]


def test_range_live_counters_are_zero_without_recent_flights(conn, monkeypatch):
    class Later:
        @staticmethod
        def time():
            return NOW + 60 * 86400
    monkeypatch.setattr(stats, "time", Later)
    payload = stats._compute_stats_sync(*RANGE)
    assert payload["flights_last_24h"] == payload["flights_last_7d"] == 0
    assert payload["trends"] == {"flights_24h_prev": 0, "flights_7d_prev": 0}


# --- results: the SQL against a plain Python reference on random data ---------

MIL, INTR, ANON = config.FLAG_MILITARY, config.FLAG_INTERESTING, config.FLAG_ANONYMOUS


@pytest.fixture
def random_db(monkeypatch):
    """Few distinct values on purpose: many ties, several types per aircraft."""
    rnd = random.Random(57)
    c = database.connect(":memory:")
    c.executescript(database.DDL)
    database._migrate(c)
    # Allocated blocks (DE, PL, US) and unallocated hexes, which are anonymous.
    icaos = [f"{p}{i:04x}" for p in ("3c", "48", "a1", "b0", "d0") for i in range(12)]
    flights = [(rnd.choice(icaos), rnd.choice((None, "SP-AAA", "D-BBBB")),
                rnd.choice((None, "A320", "B738")), NOW - rnd.randrange(40) * 86400,
                rnd.randrange(5)) for _ in range(500)]
    c.executemany(
        "INSERT INTO flights (icao_hex, registration, aircraft_type, first_seen, last_seen)"
        " VALUES (?,?,?,?,?)",
        [(i, r, t, fs, fs + d * 43200) for i, r, t, fs, d in flights])
    for table, when in (("aircraft_db", ""), ("adsbx_overrides", ", first_seen, last_seen")):
        c.executemany(
            f"INSERT INTO {table} (icao_hex, registration, type_code, type_desc, flags{when})"
            f" VALUES (?,?,?,?,?{when and ', 0, 0'})",
            [(i, rnd.choice((None, "N1")), t, t and f"{table} {t}",
              rnd.choice((0, 0, MIL, INTR, MIL | INTR)))
             for i in rnd.sample(icaos, 30) for t in [rnd.choice((None, "A320", "C172"))]])
    c.commit()
    monkeypatch.setattr(_deps, "_db", c)
    cache._cache.clear()
    yield c
    cache._cache.clear()
    c.close()


def _reference(conn):
    """Per-flight rows with everything resolved in Python."""
    adb = {r["icao_hex"]: r for r in conn.execute("SELECT * FROM aircraft_db")}
    axo = {r["icao_hex"]: r for r in conn.execute("SELECT * FROM adsbx_overrides")}
    out = []
    for f in conn.execute("SELECT * FROM flights"):
        a, x = adb.get(f["icao_hex"]), axo.get(f["icao_hex"])
        typ = f["aircraft_type"] or (a and a["type_code"]) or (x and x["type_code"])
        out.append({
            "id": f["id"], "icao_hex": f["icao_hex"], "first_seen": f["first_seen"],
            "last_seen": f["last_seen"], "aircraft_type": typ,
            "registration": f["registration"] or (a and a["registration"])
                            or (x and x["registration"]),
            "country": icao_ranges.icao_to_country(f["icao_hex"]),
            "flags": (a["flags"] if a else 0) | (x["flags"] if x else 0)
                     | (ANON if icao_ranges.is_anonymous_icao(f["icao_hex"]) else 0),
        })
    return out


@pytest.mark.parametrize("filtered", [False, True])
def test_stats_sections_match_the_reference(random_db, filtered):
    lo, hi = window = NOW - 25 * 86400, NOW - 3 * 86400
    ref = [f for f in _reference(random_db) if not filtered or lo <= f["first_seen"] < hi]
    ctx = _ctx(filtered, window)
    flags = [f["flags"] for f in ref]
    assert stats._stats_flags(random_db, ctx) == {
        "military": sum(1 for f in flags if f & MIL),
        "interesting": sum(1 for f in flags if f & INTR and not f & MIL),
        "anonymous": sum(1 for f in flags if f & ANON and not f & (MIL | INTR)),
    }

    def ranking(key, limit):
        n, ac = Counter(), defaultdict(set)
        for f in ref:
            if f[key] is not None:
                n[f[key]] += 1
                ac[f[key]].add(f["icao_hex"])
        return [(k, n[k], len(ac[k])) for k in sorted(n, key=lambda k: (-n[k], k))][:limit]

    assert [(r["country"], r["flights"], r["unique_aircraft"])
            for r in stats._stats_top_countries(random_db, ctx)] == ranking("country", 15)
    assert [(r["type"], r["flights"], r["unique_aircraft"])
            for r in stats._stats_top_aircraft_types(random_db, ctx)] == ranking("aircraft_type", 20)

    frequent = stats._stats_frequent_aircraft(random_db, ctx)
    assert [(r["icao_hex"], r["flights"]) for r in frequent] == [
        r[:2] for r in ranking("icao_hex", 15)]
    for r in frequent:
        own = [f for f in ref if f["icao_hex"] == r["icao_hex"]]
        last = max(f["last_seen"] for f in own)
        assert r["last_seen"] == last and r["flags"] == own[0]["flags"]
        assert (r["registration"], r["aircraft_type"]) in {
            (f["registration"], f["aircraft_type"]) for f in own if f["last_seen"] == last}


@pytest.mark.parametrize("branch, wanted", [
    ("all", lambda f: f & (MIL | INTR | ANON)),
    ("military", lambda f: f & MIL),
    ("interesting", lambda f: f & INTR and not f & MIL),
    ("anonymous", lambda f: f & ANON and not f & (MIL | INTR)),
])
@pytest.mark.parametrize("col", sorted(_deps._FLAGGED_SORT_COLS))
@pytest.mark.parametrize("direction", ["ASC", "DESC"])
def test_gallery_matches_the_reference(random_db, branch, wanted, col, direction):
    by_icao = defaultdict(list)
    for f in _reference(random_db):
        if wanted(f["flags"]):
            by_icao[f["icao_hex"]].append(f)
    cards = []
    for icao in sorted(by_icao):                           # tie-break: ICAO
        own = by_icao[icao]
        shown = max(own, key=lambda f: (f["last_seen"], f["id"]))
        cards.append({**shown, "flight_count": len(own),
                      "first_seen": min(f["first_seen"] for f in own)})
    cards.sort(key=lambda c: (c[col] is not None, c[col] or ""),
               reverse=direction == "DESC")                # stable; NULLs lowest
    keys = ("icao_hex", "registration", "aircraft_type", "flags", "flight_count",
            "first_seen", "last_seen", "country")
    got = []
    for offset in range(0, len(cards) + 7, 7):             # pages must not overlap
        page = aircraft._compute_flagged(branch, col, direction, 7, offset)
        assert page["total"] == len(cards)
        got += page["aircraft"]
    assert len(cards) > 5
    assert [{k: g[k] for k in keys} for g in got] == [{k: c[k] for k in keys} for c in cards]
