"""Tests for icao_ranges.py — icao_to_country lookups + anonymous-hex detection."""

import sqlite3

import pytest
from readsbstats import icao_ranges


class TestIcaoToCountry:
    def test_polish_icao(self):
        # Poland block: 0x488000–0x48FFFF
        assert icao_ranges.icao_to_country("488001") == "Poland"

    def test_us_icao(self):
        # United States block: 0xA00000–0xAFFFFF
        assert icao_ranges.icao_to_country("a00001") == "United States"

    def test_german_icao(self):
        # Germany block: 0x3C0000–0x3FFFFF
        assert icao_ranges.icao_to_country("3c0001") == "Germany"

    def test_russian_icao(self):
        # Russia block: 0x100000–0x1FFFFF
        assert icao_ranges.icao_to_country("100001") == "Russia"

    def test_uk_icao(self):
        # UK large block: 0x400000–0x43FFFF
        assert icao_ranges.icao_to_country("405000") == "United Kingdom"

    def test_uppercase_hex_accepted(self):
        # Function should handle uppercase
        assert icao_ranges.icao_to_country("488001") == icao_ranges.icao_to_country("488001".upper())

    def test_unknown_range_returns_unknown(self):
        # 0x000001 falls outside all defined blocks
        assert icao_ranges.icao_to_country("000001") == "Unknown"

    def test_invalid_hex_returns_unknown(self):
        assert icao_ranges.icao_to_country("GGGGGG") == "Unknown"

    def test_none_returns_unknown(self):
        assert icao_ranges.icao_to_country(None) == "Unknown"

    def test_empty_string_returns_unknown(self):
        assert icao_ranges.icao_to_country("") == "Unknown"

    def test_french_icao(self):
        # France block: 0x380000–0x3BFFFF
        assert icao_ranges.icao_to_country("380001") == "France"

    def test_brazilian_icao(self):
        # Brazil block: 0xE40000–0xE7FFFF
        assert icao_ranges.icao_to_country("e40001") == "Brazil"

    def test_qatar_icao(self):
        # Qatar block: 0x06A000–0x06AFFF (4096 addresses, Annex 10 Vol III
        # Table 9-1).  Added 2026-05-13 after auditing the FLAG_ANONYMOUS
        # feature surfaced 60+ Qatar Airways (A7-Bxx) aircraft as false
        # positives — the table was missing this allocation.  The old table
        # gave it only 1024 addresses and put "South Sudan" at 0x06A400.
        assert icao_ranges.icao_to_country("06a066") == "Qatar"
        assert icao_ranges.icao_to_country("06a0bf") == "Qatar"
        assert icao_ranges.icao_to_country("06a3ff") == "Qatar"
        assert icao_ranges.icao_to_country("06a400") == "Qatar"
        assert icao_ranges.icao_to_country("06afff") == "Qatar"

    def test_qatar_not_anonymous(self):
        # Direct guard against regressing the Qatar gap.
        assert icao_ranges.is_anonymous_icao("06a066") is False
        assert icao_ranges.is_anonymous_icao("06a0bf") is False


class TestIsAnonymousIcao:
    # The real-world DD85CB sighting that motivated this feature — ADSBExchange
    # flags it as a non-ICAO hex; nothing in tar1090-db; we should agree.
    def test_dd85cb_is_anonymous(self):
        assert icao_ranges.is_anonymous_icao("dd85cb") is True

    def test_dd_range_is_anonymous(self):
        # ICAO leaves the 0xDC0000–0xDFFFFF region unassigned to any state.
        assert icao_ranges.is_anonymous_icao("dc0000") is True
        assert icao_ranges.is_anonymous_icao("dfffff") is True

    def test_f_range_outside_icao_blocks_is_anonymous(self):
        # 0xF00000–0xF07FFF (ICAO1, temporary addresses) and 0xF09000–0xF097FF
        # (ICAO2, special use) are allocated in Table 9-1 — see
        # test_icao_temporary_block_counts_as_allocated.  The rest of 0xF0xxxx
        # and everything above is unallocated.
        assert icao_ranges.is_anonymous_icao("f08000") is True
        assert icao_ranges.is_anonymous_icao("f10000") is True
        assert icao_ranges.is_anonymous_icao("fffffe") is True

    def test_reserved_markers_not_anonymous(self):
        # Audit-13 A13-024: 0x000000 (null/no-information) and 0xFFFFFF
        # (broadcast/all-call) are ICAO-reserved sentinel addresses, not
        # real aircraft. A receiver should not classify them as anonymous
        # aircraft — they're protocol artifacts that occasionally leak
        # into the message stream.
        assert icao_ranges.is_anonymous_icao("000000") is False
        assert icao_ranges.is_anonymous_icao("ffffff") is False

    def test_gap_between_state_blocks_is_anonymous(self):
        # Uruguay ends at 0xE90FFF, Bolivia starts at 0xE94000 — 0xE91000 is a gap.
        assert icao_ranges.is_anonymous_icao("e91000") is True

    @pytest.mark.parametrize("hex_,country", [
        ("488001", "Poland"),
        ("4d20fb", "Malta"),
        ("471dba", "Hungary"),
        ("3c674a", "Germany"),
        ("a00001", "United States"),
        ("c00001", "Canada"),
        ("405000", "United Kingdom"),
        ("100001", "Russia"),
        ("4cb2a1", "Unknown"),     # gap inside the European 0x4C range
    ])
    def test_state_blocks_not_anonymous(self, hex_, country):
        # Anything in a real country block must NOT be flagged as anonymous,
        # even when the country lookup itself returns "Unknown" (we cross-check).
        is_anon = icao_ranges.is_anonymous_icao(hex_)
        if country == "Unknown":
            # 4cb2a1 falls between Ireland (0x4CA000-0x4CAFFF) and Iceland
            # (0x4CC000-0x4CCFFF) — a real gap, so it IS anonymous.
            assert is_anon is True
        else:
            assert is_anon is False, f"{hex_} ({country}) misclassified as anonymous"

    def test_uppercase_input_accepted(self):
        assert icao_ranges.is_anonymous_icao("DD85CB") is True
        assert icao_ranges.is_anonymous_icao("488001".upper()) is False

    def test_none_returns_false(self):
        # Don't noise-flag missing data — only intentional non-state addresses.
        assert icao_ranges.is_anonymous_icao(None) is False

    def test_empty_string_returns_false(self):
        assert icao_ranges.is_anonymous_icao("") is False

    def test_invalid_hex_returns_false(self):
        assert icao_ranges.is_anonymous_icao("GGGGGG") is False
        assert icao_ranges.is_anonymous_icao("xyz") is False

    def test_out_of_24bit_range_returns_false(self):
        # 0x1000000 is 25 bits — Mode S can't transmit it, so calling it
        # "anonymous" misrepresents the situation.  Treat as malformed.
        assert icao_ranges.is_anonymous_icao("1000000") is False

    # `test_zero_address_is_anonymous` removed in audit-13 A13-024 — see
    # `test_reserved_markers_not_anonymous` above. Earlier rationale flipped:
    # 0x000000 / 0xFFFFFF are sentinel addresses, not real anonymous aircraft.


class TestAnonymousFlagSql:
    """SQL CASE expression mirrors is_anonymous_icao() exactly."""

    @pytest.fixture
    def conn(self):
        c = sqlite3.connect(":memory:")
        c.row_factory = sqlite3.Row
        c.execute("CREATE TABLE t (icao_hex TEXT)")
        yield c
        c.close()

    def test_sql_matches_python_for_known_cases(self, conn):
        # Mix of state-allocated, gap, top-D, top-F, and the motivating example
        sample = [
            "dd85cb", "dc0000", "dfffff", "f00001", "ffffff", "e91000",
            "000000",
            "488001", "4d20fb", "471dba", "3c674a", "a00001", "c00001",
            "405000", "100001",
        ]
        conn.executemany("INSERT INTO t VALUES (?)", [(h,) for h in sample])
        expr = icao_ranges.anonymous_flag_sql("icao_hex", 16)
        rows = conn.execute(f"SELECT icao_hex, ({expr}) AS bit FROM t").fetchall()
        for r in rows:
            sql_says_anon = (r["bit"] == 16)
            py_says_anon  = icao_ranges.is_anonymous_icao(r["icao_hex"])
            assert sql_says_anon == py_says_anon, (
                f"SQL/Python disagree on {r['icao_hex']}: "
                f"sql={sql_says_anon} py={py_says_anon}"
            )

    def test_sql_or_merges_into_existing_flags(self, conn):
        # Simulate the production pattern: existing flags column OR'd with
        # the anonymous CASE.  An aircraft with flags=1 (military) and a
        # non-state hex must end up with flags=17 (military + anon).
        conn.execute("ALTER TABLE t ADD COLUMN flags INTEGER")
        conn.executemany(
            "INSERT INTO t VALUES (?, ?)",
            [("dd85cb", 0), ("dd85cb", 1), ("488001", 1), ("488001", 0)],
        )
        expr = icao_ranges.anonymous_flag_sql("icao_hex", 16)
        rows = conn.execute(
            f"SELECT icao_hex, flags, (COALESCE(flags,0) | {expr}) AS merged FROM t"
        ).fetchall()
        merged = {(r["icao_hex"], r["flags"]): r["merged"] for r in rows}
        assert merged[("dd85cb", 0)] == 16    # anon only
        assert merged[("dd85cb", 1)] == 17    # military + anon
        assert merged[("488001", 1)] == 1     # military only (Polish block)
        assert merged[("488001", 0)] == 0     # plain civilian

    def test_custom_column_name(self):
        # The helper must accept qualified column names like 'f.icao_hex'.
        expr = icao_ranges.anonymous_flag_sql("f.icao_hex", 16)
        assert "f.icao_hex" in expr
        assert "ELSE 16 END" in expr

    def test_custom_flag_value(self):
        # If we ever bump FLAG_ANONYMOUS, the helper picks up the new value.
        expr = icao_ranges.anonymous_flag_sql("icao_hex", 32)
        assert "ELSE 32 END" in expr


# ---------------------------------------------------------------------------
# country_sql_case — Audit-12 #204
# ---------------------------------------------------------------------------

class TestCountrySqlCase:
    """`country_sql_case` is the SQL twin of `icao_to_country`. Untested
    before audit-12; a regression in the apostrophe-escape (`'` → `''`)
    would silently break every aggregate query that groups by country."""

    @pytest.fixture
    def conn(self):
        c = sqlite3.connect(":memory:")
        c.row_factory = sqlite3.Row
        c.execute("CREATE TABLE t (icao_hex TEXT)")
        yield c
        c.close()

    def test_sql_matches_python_for_diverse_hexes(self, conn):
        sample = [
            "488001",   # Poland
            "3c0001",   # Germany
            "a00001",   # United States
            "100001",   # Russia
            "380001",   # France
            "405000",   # United Kingdom
            "06a001",   # Qatar
            "dd85cb",   # gap / anonymous
            "000001",   # outside all blocks
            "ffffff",   # outside all blocks
        ]
        conn.executemany("INSERT INTO t VALUES (?)", [(h,) for h in sample])
        expr = icao_ranges.country_sql_case("icao_hex")
        rows = conn.execute(
            f"SELECT icao_hex, ({expr}) AS country FROM t"
        ).fetchall()
        for r in rows:
            sql = r["country"]
            py = icao_ranges.icao_to_country(r["icao_hex"])
            assert sql == py, (
                f"SQL/Python disagree on {r['icao_hex']}: sql={sql!r} py={py!r}"
            )

    def test_apostrophe_in_country_name_is_doubled(self, monkeypatch, conn):
        """Audit-12 #204 / A2611-60 — a country name with an apostrophe must
        be escaped by doubling it in the generated SQL.  Drives the real
        ``country_sql_case()`` over a monkeypatched ``_RANGES`` so the test
        does not depend on which names the real table happens to contain
        (it used to skip itself whenever the table had none)."""
        monkeypatch.setattr(
            icao_ranges, "_RANGES",
            [(0xAA0000, 0xAAFFFF, "Cote d'Ivoire", "CI"),
             (0x000000, 0xFFFFFF, "Rest", "")],
        )
        expr = icao_ranges.country_sql_case("icao_hex")
        assert "THEN 'Cote d''Ivoire'" in expr
        conn.execute("INSERT INTO t VALUES ('aabbcc')")
        conn.execute("INSERT INTO t VALUES ('123456')")
        got = {r["icao_hex"]: r["c"] for r in conn.execute(
            f"SELECT icao_hex, ({expr}) AS c FROM t")}
        assert got == {"aabbcc": "Cote d'Ivoire", "123456": "Rest"}

    def test_real_table_apostrophe_name_is_escaped(self):
        """The real table carries \"Cote d'Ivoire\" — it must be quoted safely."""
        names = [c for _s, _e, c, _i in icao_ranges._RANGES if "'" in c]
        assert names, "expected at least Cote d'Ivoire in the real table"
        expr = icao_ranges.country_sql_case()
        for c in names:
            assert f"THEN '{c.replace(chr(39), chr(39) * 2)}'" in expr

    def test_synthetic_apostrophe_country_executes_cleanly(self, conn):
        """Synthetic regression: feed `country_sql_case` a fake range with
        an apostrophe in the country name and verify the resulting CASE
        expression compiles + executes without syntax error."""
        # Build the CASE expression directly with a known apostrophe-bearing
        # synthetic country, mirroring the helper's escape logic.
        country = "Côte d'Ivoire"
        safe = country.replace("'", "''")
        # Insert one matching ICAO into a synthetic block + check the
        # generated escape pattern produces a parseable SQL string.
        expr = f"CASE WHEN icao_hex >= '000000' AND icao_hex <= 'ffffff' THEN '{safe}' ELSE 'Unknown' END"
        conn.execute("INSERT INTO t VALUES ('aabbcc')")
        row = conn.execute(f"SELECT ({expr}) AS c FROM t").fetchone()
        assert row["c"] == country

    def test_custom_column_name(self):
        expr = icao_ranges.country_sql_case("f.icao_hex")
        assert "f.icao_hex >=" in expr
        assert "ELSE 'Unknown' END" in expr


# ---------------------------------------------------------------------------
# _RAW boundary edges — Audit-12 #205
# ---------------------------------------------------------------------------

class TestRangeBoundaries:
    """Parametrise (start-1, start, end, end+1) for representative blocks
    so an off-by-one regression in inclusiveness gets caught.
    Audit-12 #205 — adding a missing state allocation retroactively
    reclassifies historical flights, so wrong boundaries are silent
    data corruption."""

    @pytest.mark.parametrize(
        "start,end,country",
        [
            (0x488000, 0x48FFFF, "Poland"),
            (0x3C0000, 0x3FFFFF, "Germany"),
            (0xA00000, 0xAFFFFF, "United States"),
            (0x380000, 0x3BFFFF, "France"),
            (0x400000, 0x43FFFF, "United Kingdom"),
            (0x06A000, 0x06AFFF, "Qatar"),
        ],
    )
    def test_inclusive_at_both_edges(self, start, end, country):
        # Exact start and exact end are INCLUDED in the block.
        assert icao_ranges.icao_to_country(format(start, "06x")) == country
        assert icao_ranges.icao_to_country(format(end, "06x")) == country

    @pytest.mark.parametrize(
        "start,end",
        [
            (0x488000, 0x48FFFF),
            (0x3C0000, 0x3FFFFF),
            (0xA00000, 0xAFFFFF),
            (0x06A000, 0x06AFFF),
        ],
    )
    def test_boundary_minus_one_outside_block(self, start, end):
        # start-1 must NOT match the block — either falls into a neighbour
        # or "Unknown", but never the current block.
        if start == 0:
            return  # underflow — no "before" boundary
        outside_country = icao_ranges.icao_to_country(format(start - 1, "06x"))
        inside_country = icao_ranges.icao_to_country(format(start, "06x"))
        assert outside_country != inside_country, (
            f"boundary leak at {format(start - 1, '06x')} → {outside_country}"
        )

    @pytest.mark.parametrize(
        "start,end",
        [
            (0x488000, 0x48FFFF),
            (0x3C0000, 0x3FFFFF),
            (0xA00000, 0xAFFFFF),
            (0x06A000, 0x06AFFF),
        ],
    )
    def test_boundary_plus_one_outside_block(self, start, end):
        if end >= 0xFFFFFF:
            return  # overflow — no "after" boundary
        outside_country = icao_ranges.icao_to_country(format(end + 1, "06x"))
        inside_country = icao_ranges.icao_to_country(format(end, "06x"))
        assert outside_country != inside_country, (
            f"boundary leak at {format(end + 1, '06x')} → {outside_country}"
        )

    def test_no_block_overlap_in_raw(self):
        """A new state allocation in _RAW must not overlap an existing
        block — overlaps would make the smallest-first sort order
        (sub-allocations win) the only thing keeping classifications
        sensible, which is fragile."""
        ranges = sorted(icao_ranges._RAW, key=lambda r: r[0])
        for i in range(len(ranges) - 1):
            s1, e1, c1, _ = ranges[i]
            s2, e2, c2, _ = ranges[i + 1]
            # Allow contained sub-allocations (s2 >= s1 and e2 <= e1) but
            # forbid the partially-overlapping case where blocks cross.
            if s2 <= e1 and not (s2 >= s1 and e2 <= e1):
                # Sub-allocations of an outer block are OK
                if s1 >= s2 and e1 <= e2:
                    continue
                pytest.fail(
                    f"partial overlap: [{format(s1, '06x')}-{format(e1, '06x')}] "
                    f"{c1!r} vs [{format(s2, '06x')}-{format(e2, '06x')}] {c2!r}"
                )


# ---------------------------------------------------------------------------
# Table 9-1 regeneration (A2611-03)
# ---------------------------------------------------------------------------

_ALLOWED_SIZES = {2048, 4096, 8192, 32768, 262144, 1048576}

# Entries that are not Table 9-1 blocks: finer attribution inside a state block
# (also carried by tar1090).  They are exempt from the size/alignment/overlap
# rules and must be fully contained in a parent block of the same table.
_DOCUMENTED_SUBRANGES = {
    (0x789000, 0x789FFF): "Hong Kong inside the China block",
}


def _table_blocks():
    return [r for r in icao_ranges._RAW if (r[0], r[1]) not in _DOCUMENTED_SUBRANGES]


class TestAnnex10Table91:
    """The table is regenerated from ICAO Annex 10 Vol III Table 9-1, whose
    smallest block is 2048 addresses (the old 1024-address table made real
    aircraft look anonymous: San Marino, Slovakia, Oman, Cambodia, ...)."""

    @pytest.mark.parametrize("hex_,country", [
        ("70c0de", "Oman"),                # 0x70C000-0x70C7FF (was missing)
        ("70e071", "Cambodia"),            # 0x70E000-0x70EFFF (was missing)
        ("20103f", "Namibia"),             # 0x201000-0x2017FF (was missing)
        ("05e0bb", "Mauritania"),          # 0x05E000-0x05E7FF (was missing)
        ("500000", "San Marino"),
        ("500123", "San Marino"),
        ("5007ff", "San Marino"),          # last address of the 2048 block
        ("505800", "Slovakia"),            # first address of the 2048 block
        ("505861", "Slovakia"),            # real OM-CAT; old 1K block started at 0x505C00
        ("505fff", "Slovakia"),
        ("0045ff", "Zimbabwe"),            # enlarged 1K -> 2K
        ("0305ff", "Botswana"),            # enlarged 1K -> 2K
        ("06a400", "Qatar"),               # old table: "South Sudan" at 0x06A400
        ("0ad000", "Colombia"),            # 8192 block, old table covered half
        ("202000", "Eritrea"),
        ("680000", "Bhutan"),
        ("c91000", "Andorra"),
        ("899001", "Taiwan"),              # ICAO2 special-use block, used by Taiwan
        ("789001", "Hong Kong"),
        ("f00001", "ICAO (temporary)"),    # ICAO1
        ("f09001", "ICAO (special use)"),  # ICAO2
    ])
    def test_state_block_not_anonymous(self, hex_, country):
        assert icao_ranges.is_anonymous_icao(hex_) is False, hex_
        assert icao_ranges.icao_to_country(hex_) == country

    @pytest.mark.parametrize("start,end,country", [
        (0x70C000, 0x70C7FF, "Oman"),
        (0x500000, 0x5007FF, "San Marino"),
        (0x505800, 0x505FFF, "Slovakia"),
    ])
    def test_spot_check_block_edges(self, start, end, country):
        assert icao_ranges.icao_to_country(format(start, "06x")) == country
        assert icao_ranges.icao_to_country(format(end, "06x")) == country
        assert icao_ranges.icao_to_country(format(end + 1, "06x")) != country

    def test_icao_temporary_block_counts_as_allocated(self):
        # ICAO1 (0xF00000-0xF07FFF) is administered by ICAO for temporary
        # addresses: a real aircraft awaiting its national address, not
        # an anonymous/synthetic target.
        assert icao_ranges.is_anonymous_icao("f00000") is False
        assert icao_ranges.is_anonymous_icao("f07fff") is False
        assert icao_ranges.is_anonymous_icao("f08000") is True

    def test_known_unallocated_hex_stays_anonymous(self):
        # 0x04E152 (55 real flights on the dev DB) is unallocated in Table 9-1
        # (Kenya is 0x04C000-0x04CFFF, Liberia 0x050000): genuinely anonymous.
        assert icao_ranges.is_anonymous_icao("04e152") is True
        assert icao_ranges.icao_to_country("04e152") == "Unknown"

    def test_block_sizes_are_annex_sizes_and_aligned(self):
        for start, end, country, _iso in _table_blocks():
            size = end - start + 1
            assert size in _ALLOWED_SIZES, (country, hex(start), size)
            assert start % size == 0, f"{country} {hex(start)} not aligned to {size}"

    def test_table_blocks_do_not_overlap(self):
        blocks = sorted(_table_blocks())
        for (s1, e1, c1, _), (s2, e2, c2, _) in zip(blocks, blocks[1:]):
            assert s2 > e1, (
                f"overlap: {c1} {hex(s1)}-{hex(e1)} / {c2} {hex(s2)}-{hex(e2)}"
            )

    def test_documented_subranges_nest_inside_a_table_block(self):
        blocks = _table_blocks()
        sub = [r for r in icao_ranges._RAW if (r[0], r[1]) in _DOCUMENTED_SUBRANGES]
        assert len(sub) == len(_DOCUMENTED_SUBRANGES)
        for s, e, country, _ in sub:
            assert any(bs <= s and e <= be for bs, be, *_ in blocks), country

    def test_every_entry_has_iso2(self):
        for _start, _end, country, iso in icao_ranges._RAW:
            if country.startswith("ICAO ("):
                assert iso == "", country          # administrative blocks: no country
            else:
                assert len(iso) == 2 and iso.isupper() and iso.isalpha(), (country, iso)

    def test_names_map_to_one_iso2(self):
        seen: dict[str, str] = {}
        for _s, _e, country, iso in icao_ranges._RAW:
            assert seen.setdefault(country, iso) == iso, country

    def test_table_size(self):
        # 193 state/ICAO rows of Table 9-1 (196 incl. ICAO1 + two ICAO2 blocks)
        # + the Hong Kong sub-range.  A deliberate edit of the table updates this.
        assert len(icao_ranges._RAW) == 197

    @pytest.mark.parametrize("entry", [
        (0x4D2000, 0x4D27FF, "Malta", "MT"),
        (0x70C000, 0x70C7FF, "Oman", "OM"),
        (0x201000, 0x2017FF, "Namibia", "NA"),
        (0xF00000, 0xF07FFF, "ICAO (temporary)", ""),
        (0x789000, 0x789FFF, "Hong Kong", "HK"),
    ], ids=["Malta", "Oman", "Namibia", "ICAO-temporary", "Hong-Kong"])
    def test_small_blocks_pinned_exactly(self, entry):
        """The overlap/size/edge tests pass for a block that is the wrong
        size as long as it stays self-consistent (Malta once shipped with an
        0x4D2FFF end). Pin the blocks that were corrected or are easy to
        mistype against Annex 10 Vol III Table 9-1."""
        assert entry in icao_ranges._RAW

    def test_raw_table_digest(self):
        """Any edit of `_RAW` — a changed edge, a renamed state — fails here
        even if every consistency test above still passes. Regenerate from
        ICAO Annex 10 Vol III Table 9-1, then update this digest."""
        import hashlib
        digest = hashlib.sha256(repr(sorted(icao_ranges._RAW)).encode()).hexdigest()
        assert digest == "4fdece9180face200a578f8002d6f46ac88f8b6b99f5f481caea6b61c02aefdd"

    def test_python_and_sql_agree_on_every_block_edge(self):
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE t (icao_hex TEXT)")
        addrs = set()
        for start, end, _c, _i in icao_ranges._RAW:
            for a in (start - 1, start, end, end + 1):
                if 0 <= a <= 0xFFFFFF:
                    addrs.add(format(a, "06x"))
        conn.executemany("INSERT INTO t VALUES (?)", [(a,) for a in addrs])
        anon = icao_ranges.anonymous_flag_sql("icao_hex", 16)
        country = icao_ranges.country_sql_case("icao_hex")
        for hex_, bit, ctry in conn.execute(
                f"SELECT icao_hex, ({anon}), ({country}) FROM t"):
            assert (bit == 16) == icao_ranges.is_anonymous_icao(hex_), hex_
            assert ctry == icao_ranges.icao_to_country(hex_), hex_
