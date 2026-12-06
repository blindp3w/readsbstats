"""
Tests for adsbx_enricher.py — ADSBexchange military/flag enrichment.
Uses an in-memory SQLite database; no real network I/O.
"""

import importlib
import time

import pytest

from readsbstats import collector, config, enrichment


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

from tests._helpers import make_db  # noqa: E402 — kept under section header


def insert_flight(conn, *, icao="aabbcc", callsign="LOT123",
                  first_seen=1_000_000, last_seen=1_003_600, active=False):
    cur = conn.execute(
        """INSERT INTO flights
           (icao_hex, callsign, first_seen, last_seen, total_positions,
            lat_min, lat_max, lon_min, lon_max)
           VALUES (?,?,?,?,10,0,0,0,0)""",
        (icao, callsign, first_seen, last_seen),
    )
    fid = cur.lastrowid
    if active:
        conn.execute(
            "INSERT INTO active_flights (icao_hex, flight_id, last_seen) VALUES (?,?,?)",
            (icao, fid, last_seen),
        )
    conn.commit()
    return fid


# ---------------------------------------------------------------------------
# _parse_area_response
# ---------------------------------------------------------------------------

class TestParseAreaResponse:
    @pytest.fixture(autouse=True)
    def setup(self):
        from readsbstats import adsbx_enricher
        importlib.reload(adsbx_enricher)
        self.parse = adsbx_enricher._parse_area_response
        yield

    def test_valid_military_aircraft(self):
        data = {"ac": [
            {"hex": "3C6752", "dbFlags": 1, "r": "98+07", "t": "EF2K",
             "desc": "Eurofighter Typhoon", "flight": "GAF123"},
        ]}
        results = self.parse(data)
        assert len(results) == 1
        assert results[0]["icao_hex"] == "3c6752"
        assert results[0]["flags"] == 1
        assert results[0]["registration"] == "98+07"
        assert results[0]["type_code"] == "EF2K"
        assert results[0]["type_desc"] == "Eurofighter Typhoon"

    def test_coerce_flags_inf_is_absent(self):
        from readsbstats import adsbx_enricher
        assert adsbx_enricher._coerce_flags(float("inf")) is None
        assert adsbx_enricher._coerce_flags(float("-inf")) is None

    def test_coerce_flags_bool_is_absent(self):
        from readsbstats import adsbx_enricher
        assert adsbx_enricher._coerce_flags(True) is None
        assert adsbx_enricher._coerce_flags(False) is None

    def test_json_1e999_does_not_drop_other_aircraft(self):
        """json.loads('1e999') -> inf; int(inf) raised OverflowError and aborted
        the whole area response (A2612-16)."""
        import json
        data = json.loads(
            '{"ac": [{"hex": "aaa111", "dbFlags": 1e999, "r": "REG-1"},'
            ' {"hex": "bbb222", "dbFlags": 1, "r": "REG-2"}]}'
        )
        results = self.parse(data)
        by_hex = {r["icao_hex"]: r for r in results}
        assert by_hex["bbb222"]["flags"] == 1
        assert by_hex["aaa111"]["flags"] is None
        assert by_hex["aaa111"]["registration"] == "REG-1"

    def test_multiple_aircraft(self):
        data = {"ac": [
            {"hex": "aaa111", "dbFlags": 1, "r": "MIL-1", "t": "F16", "desc": "F-16"},
            {"hex": "bbb222", "dbFlags": 0, "r": "SP-LRA", "t": "B738", "desc": "Boeing 737-800"},
            {"hex": "ccc333", "dbFlags": 2, "r": None, "t": "G5", "desc": "Gulfstream V"},
        ]}
        results = self.parse(data)
        assert len(results) == 3
        assert results[0]["flags"] == 1
        assert results[1]["flags"] == 0
        assert results[2]["flags"] == 2

    def test_empty_ac_array(self):
        assert self.parse({"ac": []}) == []

    def test_missing_ac_key(self):
        assert self.parse({}) == []
        assert self.parse({"ac": None}) == []

    def test_hex_stripped_and_lowered(self):
        data = {"ac": [{"hex": " 3C6752 ", "dbFlags": 1, "r": "X", "t": None, "desc": None}]}
        results = self.parse(data)
        assert results[0]["icao_hex"] == "3c6752"

    def test_skips_entry_without_hex(self):
        data = {"ac": [
            {"dbFlags": 1, "r": "X", "t": "F16", "desc": "F-16"},
            {"hex": "", "dbFlags": 1, "r": "Y", "t": "F16", "desc": "F-16"},
        ]}
        assert self.parse(data) == []

    def test_skips_entry_with_no_useful_data(self):
        """BE-5: a genuinely empty entry has dbFlags *absent* (None → flags None)
        and no metadata. An explicit dbFlags: 0 is present-and-meaningful — see
        test_explicit_zero_dbflags_is_present — so it is NOT skipped."""
        data = {"ac": [{"hex": "aaa111", "dbFlags": None, "r": None, "t": None, "desc": None}]}
        assert self.parse(data) == []

    def test_dbflags_string_parsed(self):
        data = {"ac": [{"hex": "aaa111", "dbFlags": "1", "r": "X", "t": None, "desc": None}]}
        results = self.parse(data)
        assert results[0]["flags"] == 1

    def test_dbflags_invalid_treated_as_absent(self):
        """BE-5: an unparseable dbFlags is non-destructive — flags is None so
        the UPSERT's COALESCE preserves any stored flag bits."""
        data = {"ac": [{"hex": "aaa111", "dbFlags": "bad", "r": "X", "t": None, "desc": None}]}
        results = self.parse(data)
        assert results[0]["flags"] is None

    def test_dbflags_none_treated_as_absent(self):
        """BE-5: missing dbFlags must not clear stored flags — flags is None."""
        data = {"ac": [{"hex": "aaa111", "dbFlags": None, "r": "SP-LRA", "t": None, "desc": None}]}
        results = self.parse(data)
        assert results[0]["flags"] is None

    def test_registration_and_type_stripped(self):
        data = {"ac": [{"hex": "aaa111", "dbFlags": 1, "r": " SP-LRA ", "t": " B738 ", "desc": " Boeing "}]}
        r = self.parse(data)[0]
        assert r["registration"] == "SP-LRA"
        assert r["type_code"] == "B738"
        assert r["type_desc"] == "Boeing"

    def test_registration_type_desc_length_capped(self):
        """PY-10 (Audit 2026-05-31): overlong upstream strings must be
        bounded before persistence so a single malformed field can't bloat
        adsbx_overrides or downstream Telegram/UI surfaces."""
        data = {"ac": [{
            "hex": "aaa111", "dbFlags": 1,
            "r":    "X" * 10_000,
            "t":    "Y" * 10_000,
            "desc": "Z" * 10_000,
        }]}
        r = self.parse(data)[0]
        assert len(r["registration"]) == 32   # matches collector._cap("r", 32)
        assert len(r["type_code"])    == 16   # matches collector._cap("t", 16)
        assert len(r["type_desc"])    == 128  # type_desc has no collector cap; new bound

    def test_combined_flags(self):
        data = {"ac": [{"hex": "aaa111", "dbFlags": 5, "r": "X", "t": None, "desc": None}]}
        results = self.parse(data)
        assert results[0]["flags"] == 5  # military(1) + PIA(4)

    # Audit-12 #156 — reject malformed icao_hex before it lands in the
    # adsbx_overrides PK column.

    def test_skips_hex_with_wrong_length(self):
        data = {"ac": [
            {"hex": "abc",       "dbFlags": 1, "r": "X", "t": None, "desc": None},  # too short
            {"hex": "deadbeef",  "dbFlags": 1, "r": "X", "t": None, "desc": None},  # too long
            {"hex": "aabbcc",    "dbFlags": 1, "r": "X", "t": None, "desc": None},  # valid baseline
        ]}
        results = self.parse(data)
        assert [r["icao_hex"] for r in results] == ["aabbcc"]

    def test_skips_hex_with_non_hex_chars(self):
        data = {"ac": [
            {"hex": "xyz123", "dbFlags": 1, "r": "X", "t": None, "desc": None},
            {"hex": "abz123", "dbFlags": 1, "r": "X", "t": None, "desc": None},
            {"hex": "abcdef", "dbFlags": 1, "r": "X", "t": None, "desc": None},  # valid
        ]}
        results = self.parse(data)
        assert [r["icao_hex"] for r in results] == ["abcdef"]

    def test_accepts_full_hex_alphabet(self):
        data = {"ac": [{"hex": "0123ef", "dbFlags": 1, "r": "X", "t": None, "desc": None}]}
        results = self.parse(data)
        assert results[0]["icao_hex"] == "0123ef"

    def test_anonymous_tilde_prefix_stripped(self):
        """Some feeds prepend `~` to anonymous Mode-S addresses; the parser
        already lowercases via strip+lower, but the tilde character is not
        valid hex. Verify it's rejected (we never want `~abcdef` in the PK)."""
        data = {"ac": [{"hex": "~abcdef", "dbFlags": 1, "r": "X", "t": None, "desc": None}]}
        results = self.parse(data)
        assert results == []

    # BE-5 (Audit 2026-05-31): defensive parsing + flag masking.

    def test_negative_dbflags_treated_as_absent(self):
        """A negative dbFlags is malformed — masking it (-1 & 15 == 15 in
        Python two's complement) would spuriously set every flag. Treat as
        absent (None) so it neither sets nor clears stored flags."""
        data = {"ac": [{"hex": "aaa111", "dbFlags": -1, "r": "X", "t": None, "desc": None}]}
        results = self.parse(data)
        assert results[0]["flags"] is None

    def test_huge_dbflags_masked_to_known_bits(self):
        """Only the four known flag bits (military|interesting|PIA|LADD = 15)
        are kept; out-of-range bits are dropped."""
        data = {"ac": [{"hex": "aaa111", "dbFlags": 255, "r": "X", "t": None, "desc": None}]}
        results = self.parse(data)
        assert results[0]["flags"] == 15

    def test_explicit_zero_dbflags_is_present(self):
        """dbFlags: 0 is present-and-zero (upstream says 'no special flags') —
        distinct from absent. flags == 0 so the UPSERT clears stored bits."""
        data = {"ac": [{"hex": "aaa111", "dbFlags": 0, "r": "X", "t": None, "desc": None}]}
        results = self.parse(data)
        assert results[0]["flags"] == 0

    def test_non_dict_entries_skipped(self):
        """Malformed `ac` items (string / None / int) must be skipped, not
        raise AttributeError and abort the whole parse."""
        data = {"ac": [
            "not-a-dict",
            None,
            42,
            {"hex": "abcdef", "dbFlags": 1, "r": "X", "t": None, "desc": None},
        ]}
        results = self.parse(data)
        assert [r["icao_hex"] for r in results] == ["abcdef"]

    def test_ac_not_a_list_returns_empty(self):
        """A non-list `ac` value (corrupt upstream) yields no entries."""
        assert self.parse({"ac": "garbage"}) == []
        assert self.parse({"ac": {"hex": "abcdef"}}) == []


# ---------------------------------------------------------------------------
# _upsert_overrides
# ---------------------------------------------------------------------------

class TestUpsertOverrides:
    @pytest.fixture(autouse=True)
    def setup(self):
        from readsbstats import adsbx_enricher
        importlib.reload(adsbx_enricher)
        importlib.reload(enrichment)
        self.enricher = adsbx_enricher
        self.conn = make_db()
        yield
        self.conn.close()

    def test_insert_new_entry(self):
        entries = [{"icao_hex": "aaa111", "flags": 1,
                    "registration": "98+07", "type_code": "EF2K",
                    "type_desc": "Eurofighter Typhoon"}]
        count = self.enricher._upsert_overrides(self.conn, entries)
        assert count == 1
        row = self.conn.execute(
            "SELECT * FROM adsbx_overrides WHERE icao_hex = 'aaa111'"
        ).fetchone()
        assert row is not None
        assert row["flags"] == 1
        assert row["registration"] == "98+07"
        assert row["type_code"] == "EF2K"
        assert row["first_seen"] > 0
        assert row["last_seen"] == row["first_seen"]

    def test_update_existing_entry_updates_flags_and_last_seen(self):
        entries = [{"icao_hex": "aaa111", "flags": 1,
                    "registration": "98+07", "type_code": "EF2K",
                    "type_desc": "Eurofighter"}]
        self.enricher._upsert_overrides(self.conn, entries)
        first = self.conn.execute(
            "SELECT first_seen FROM adsbx_overrides WHERE icao_hex = 'aaa111'"
        ).fetchone()["first_seen"]

        # Update with new flags
        entries2 = [{"icao_hex": "aaa111", "flags": 3,
                     "registration": None, "type_code": None,
                     "type_desc": None}]
        self.enricher._upsert_overrides(self.conn, entries2)
        row = self.conn.execute(
            "SELECT * FROM adsbx_overrides WHERE icao_hex = 'aaa111'"
        ).fetchone()
        assert row["flags"] == 3
        assert row["registration"] == "98+07"  # kept from first insert
        assert row["type_code"] == "EF2K"      # kept from first insert
        assert row["first_seen"] == first       # unchanged

    def test_upsert_invalidates_enrichment_cache(self):
        enrichment._adsbx_cache.put("aaa111", {"flags": 0})
        entries = [{"icao_hex": "aaa111", "flags": 1,
                    "registration": "X", "type_code": None, "type_desc": None}]
        self.enricher._upsert_overrides(self.conn, entries)
        assert "aaa111" not in enrichment._adsbx_cache

    def test_empty_entries_returns_zero(self):
        assert self.enricher._upsert_overrides(self.conn, []) == 0

    def test_absent_flags_preserve_stored_value(self):
        """BE-5: a later poll missing dbFlags (flags=None) must NOT clear the
        flag bits stored from an earlier poll — COALESCE keeps the old value."""
        self.enricher._upsert_overrides(self.conn, [
            {"icao_hex": "aaa111", "flags": 2,
             "registration": "SP-LRA", "type_code": "B738", "type_desc": None},
        ])
        # Second poll: reg refreshed, but dbFlags absent → flags None.
        self.enricher._upsert_overrides(self.conn, [
            {"icao_hex": "aaa111", "flags": None,
             "registration": "SP-NEW", "type_code": None, "type_desc": None},
        ])
        row = self.conn.execute(
            "SELECT flags, registration FROM adsbx_overrides WHERE icao_hex='aaa111'"
        ).fetchone()
        assert row["flags"] == 2          # preserved, not cleared
        assert row["registration"] == "SP-NEW"  # reg still refreshes

    def test_present_zero_flags_clears_stored_value(self):
        """BE-5: an explicit dbFlags: 0 (flags=0, present) DOES clear stored
        bits — upstream said the aircraft is no longer flagged."""
        self.enricher._upsert_overrides(self.conn, [
            {"icao_hex": "aaa111", "flags": 2,
             "registration": "SP-LRA", "type_code": None, "type_desc": None},
        ])
        self.enricher._upsert_overrides(self.conn, [
            {"icao_hex": "aaa111", "flags": 0,
             "registration": None, "type_code": None, "type_desc": None},
        ])
        flags = self.conn.execute(
            "SELECT flags FROM adsbx_overrides WHERE icao_hex='aaa111'"
        ).fetchone()["flags"]
        assert flags == 0

    def test_insert_with_absent_flags_is_null_safe(self):
        """A brand-new row whose dbFlags was absent stores NULL flags; reads
        must treat that as 0 (all consumers COALESCE)."""
        self.enricher._upsert_overrides(self.conn, [
            {"icao_hex": "aaa111", "flags": None,
             "registration": "SP-LRA", "type_code": None, "type_desc": None},
        ])
        row = self.conn.execute(
            "SELECT COALESCE(flags, 0) AS f FROM adsbx_overrides WHERE icao_hex='aaa111'"
        ).fetchone()
        assert row["f"] == 0


class TestPurgeStaleOverrides:
    """Code-review follow-up: complement to the preserve-confirmed-data
    UPSERT. Adsbx overrides for airframes not seen in a long time get
    purged so genuinely stale metadata can re-confirm on the next
    sighting instead of persisting forever via COALESCE."""

    @pytest.fixture(autouse=True)
    def setup(self):
        importlib.reload(enrichment)
        self.conn = make_db()
        yield
        self.conn.close()

    def _seed(self, icao: str, last_seen: int) -> None:
        self.conn.execute(
            "INSERT INTO adsbx_overrides "
            "(icao_hex, flags, registration, type_code, type_desc, first_seen, last_seen) "
            "VALUES (?, 1, 'SP-OLD', 'B738', 'Boeing 737', ?, ?)",
            (icao, last_seen - 86400, last_seen),
        )
        self.conn.commit()

    def test_purge_deletes_rows_older_than_ttl(self):
        now = int(time.time())
        self._seed("old001", now - 400 * 86400)        # 400 days old → delete
        self._seed("old002", now - 200 * 86400)        # 200 days old → delete
        self._seed("new001", now - 100 * 86400)        # 100 days old → keep

        from readsbstats import adsbx_enricher
        deleted = adsbx_enricher.purge_stale_overrides(self.conn, max_age_days=180)

        assert deleted == 2
        remaining = {r["icao_hex"] for r in self.conn.execute(
            "SELECT icao_hex FROM adsbx_overrides"
        ).fetchall()}
        assert remaining == {"new001"}

    def test_purge_disabled_when_max_age_zero(self):
        now = int(time.time())
        self._seed("old001", now - 1000 * 86400)
        from readsbstats import adsbx_enricher
        deleted = adsbx_enricher.purge_stale_overrides(self.conn, max_age_days=0)
        assert deleted == 0
        assert self.conn.execute(
            "SELECT COUNT(*) FROM adsbx_overrides"
        ).fetchone()[0] == 1

    def test_purge_returns_zero_when_no_stale_rows(self):
        now = int(time.time())
        self._seed("fresh001", now - 10 * 86400)
        from readsbstats import adsbx_enricher
        deleted = adsbx_enricher.purge_stale_overrides(self.conn, max_age_days=180)
        assert deleted == 0


# ---------------------------------------------------------------------------
# enrichment.lookup_adsbx
# ---------------------------------------------------------------------------

class TestLookupAdsbx:
    @pytest.fixture(autouse=True)
    def setup(self):
        importlib.reload(enrichment)
        self.conn = make_db()
        yield
        self.conn.close()

    def test_lookup_existing(self):
        now = int(time.time())
        self.conn.execute(
            "INSERT INTO adsbx_overrides VALUES (?,?,?,?,?,?,?)",
            ("aaa111", 1, "98+07", "EF2K", "Eurofighter", now, now),
        )
        self.conn.commit()
        result = enrichment.lookup_adsbx(self.conn, "aaa111")
        assert result is not None
        assert result["flags"] == 1
        assert result["registration"] == "98+07"

    def test_lookup_missing_returns_none(self):
        result = enrichment.lookup_adsbx(self.conn, "zzz999")
        assert result is None

    def test_lookup_caches_result(self):
        now = int(time.time())
        self.conn.execute(
            "INSERT INTO adsbx_overrides VALUES (?,?,?,?,?,?,?)",
            ("aaa111", 1, "X", "F16", "F-16", now, now),
        )
        self.conn.commit()
        enrichment.lookup_adsbx(self.conn, "aaa111")
        assert "aaa111" in enrichment._adsbx_cache

    def test_lookup_caches_none_for_missing(self):
        enrichment.lookup_adsbx(self.conn, "zzz999")
        assert "zzz999" in enrichment._adsbx_cache
        assert enrichment._adsbx_cache["zzz999"] is None

    def test_invalidate_busts_cache(self):
        enrichment._adsbx_cache.put("aaa111", {"flags": 1})
        enrichment.invalidate_adsbx("aaa111")
        assert "aaa111" not in enrichment._adsbx_cache

    def test_clear_cache_clears_adsbx(self):
        enrichment._adsbx_cache.put("aaa111", {"flags": 1})
        enrichment.clear_cache()
        assert "aaa111" not in enrichment._adsbx_cache


# ---------------------------------------------------------------------------
# _fetch_area — mock HTTP
# ---------------------------------------------------------------------------

class TestFetchArea:
    @pytest.fixture(autouse=True)
    def setup(self):
        from readsbstats import adsbx_enricher
        importlib.reload(adsbx_enricher)
        self.enricher = adsbx_enricher
        yield

    def test_fetch_raises_transient_on_network_error(self, monkeypatch):
        from readsbstats import http_safe

        def fake_safe_get(client, url, **kwargs):
            raise ConnectionError("network down")

        monkeypatch.setattr(http_safe, "safe_httpx_get", fake_safe_get)
        with pytest.raises(self.enricher._TransientError):
            self.enricher._fetch_area()

    def test_fetch_raises_transient_on_http_error(self, monkeypatch):
        import httpx
        from readsbstats import http_safe

        def fake_safe_get(client, url, **kwargs):
            resp = httpx.Response(429, request=httpx.Request("GET", "http://test"))
            raise httpx.HTTPStatusError("rate limited", request=resp.request, response=resp)

        monkeypatch.setattr(http_safe, "safe_httpx_get", fake_safe_get)
        with pytest.raises(self.enricher._TransientError):
            self.enricher._fetch_area()

    def test_http_error_logged_as_one_line(self, monkeypatch, caplog, tmp_path):
        """httpx's HTTPStatusError text has a second 'For more information'
        line that journald splits into a separate entry — one record, no \\n."""
        import logging
        import httpx
        from readsbstats import http_safe

        def fake_safe_get(client, url, **kwargs):
            resp = httpx.Response(403, request=httpx.Request("GET", url))
            resp.raise_for_status()

        class _Stop(BaseException):
            pass

        def stop_sleep(_):
            raise _Stop

        monkeypatch.setattr(http_safe, "safe_httpx_get", fake_safe_get)
        monkeypatch.setattr(config, "ADSBX_ENABLED", True)
        monkeypatch.setattr(self.enricher.time, "sleep", stop_sleep)
        monkeypatch.setattr(self.enricher, "_poll_area",
                            lambda conn, client: self.enricher._fetch_area(client))
        with caplog.at_level(logging.WARNING, logger="adsbx_enricher"):
            with pytest.raises(_Stop):
                self.enricher.run_enricher_loop(str(tmp_path / "t.db"))
        recs = [r for r in caplog.records if "poll failed" in r.getMessage()]
        assert len(recs) == 1
        msg = recs[0].getMessage()
        assert "403" in msg and "\n" not in msg

    def test_fetch_raises_permanent_on_redirect(self, monkeypatch):
        """The airplanes.live API doesn't legitimately redirect; treat a 3xx
        as PERMANENT (audit-13 A13-021) — retries will hit the same failure.
        """
        from readsbstats import http_safe

        def fake_safe_get(client, url, **kwargs):
            raise http_safe.UnsafeURLError(
                f"redirect blocked: GET {url} -> 302 -> 'https://attacker.example/'"
            )

        monkeypatch.setattr(http_safe, "safe_httpx_get", fake_safe_get)
        with pytest.raises(self.enricher._PermanentError):
            self.enricher._fetch_area()

    def test_fetch_raises_permanent_on_oversized_response(self, monkeypatch):
        # Audit-13 A13-021: size-cap exceeded is a permanent policy error.
        from readsbstats import http_safe

        def fake_safe_get(client, url, **kwargs):
            raise http_safe.UnsafeURLError(
                f"response from {url} exceeded max_bytes=4194304 (got 10485760)"
            )

        monkeypatch.setattr(http_safe, "safe_httpx_get", fake_safe_get)
        with pytest.raises(self.enricher._PermanentError):
            self.enricher._fetch_area()


class TestFetchAreaCall:
    """`_fetch_area`'s inner `_call`: raise_for_status + .json() contract."""

    @pytest.fixture(autouse=True)
    def setup(self):
        from readsbstats import adsbx_enricher
        importlib.reload(adsbx_enricher)
        self.enricher = adsbx_enricher
        yield

    def test_returns_parsed_json_using_supplied_client(self, monkeypatch):
        import httpx
        from readsbstats import http_safe

        seen = {}

        def fake_safe_get(client, url, **kwargs):
            seen["client"] = client
            seen["url"] = url
            seen["max_bytes"] = kwargs.get("max_bytes")
            return httpx.Response(
                200, json={"ac": [{"hex": "aaa111"}]},
                request=httpx.Request("GET", url),
            )

        monkeypatch.setattr(http_safe, "safe_httpx_get", fake_safe_get)
        sentinel_client = object()
        data = self.enricher._fetch_area(sentinel_client)
        assert data == {"ac": [{"hex": "aaa111"}]}
        assert seen["client"] is sentinel_client
        assert seen["url"].startswith(config.ADSBX_API_URL + "/point/")
        assert seen["max_bytes"] == self.enricher._RESPONSE_MAX_BYTES

    def test_one_shot_client_path_returns_json(self, monkeypatch):
        import httpx
        from readsbstats import http_safe

        monkeypatch.setattr(
            http_safe, "safe_httpx_get",
            lambda client, url, **kw: httpx.Response(
                200, json={"ac": []}, request=httpx.Request("GET", url)),
        )
        assert self.enricher._fetch_area() == {"ac": []}

    def test_http_error_status_becomes_transient(self, monkeypatch):
        import httpx
        from readsbstats import http_safe

        monkeypatch.setattr(
            http_safe, "safe_httpx_get",
            lambda client, url, **kw: httpx.Response(
                503, text="busy", request=httpx.Request("GET", url)),
        )
        with pytest.raises(self.enricher._TransientError):
            self.enricher._fetch_area(object())

    def test_invalid_json_body_becomes_transient(self, monkeypatch):
        import httpx
        from readsbstats import http_safe

        monkeypatch.setattr(
            http_safe, "safe_httpx_get",
            lambda client, url, **kw: httpx.Response(
                200, content=b"<html>not json", request=httpx.Request("GET", url)),
        )
        with pytest.raises(self.enricher._TransientError):
            self.enricher._fetch_area(object())


class _StopLoop(Exception):
    """Private sentinel used to break out of the enricher's infinite loop."""


class TestRunEnricherLoop:
    """`run_enricher_loop`: disabled guard + backoff schedule."""

    @pytest.fixture(autouse=True)
    def setup(self, monkeypatch):
        from readsbstats import adsbx_enricher, database
        importlib.reload(adsbx_enricher)
        self.enricher = adsbx_enricher
        self.conn = make_db()
        monkeypatch.setattr(database, "connect", lambda path: self.conn)
        monkeypatch.setattr(config, "ADSBX_ENABLED", True)
        monkeypatch.setattr(config, "ADSBX_POLL_INTERVAL", 60)
        self.sleeps = []
        yield
        self.conn.close()

    def _drive(self, monkeypatch, outcomes):
        """Run the loop; each poll consumes one outcome (exception or None).

        sleep() records durations and raises _StopLoop once outcomes are used up.
        """
        outcomes = list(outcomes)
        polls = []

        def fake_poll(conn, client=None):
            polls.append(client)
            exc = outcomes[len(polls) - 1]
            if exc is not None:
                raise exc
            return 0

        def fake_sleep(secs):
            self.sleeps.append(secs)
            if len(self.sleeps) >= len(outcomes):
                raise _StopLoop

        monkeypatch.setattr(self.enricher, "_poll_area", fake_poll)
        monkeypatch.setattr(self.enricher.time, "sleep", fake_sleep)
        with pytest.raises(_StopLoop):
            self.enricher.run_enricher_loop(":memory:")
        return polls

    def test_disabled_returns_without_connecting_or_polling(self, monkeypatch, caplog):
        from readsbstats import database
        monkeypatch.setattr(config, "ADSBX_ENABLED", False)

        def boom(*a, **k):
            raise AssertionError("must not be reached when disabled")

        monkeypatch.setattr(database, "connect", boom)
        monkeypatch.setattr(self.enricher, "_poll_area", boom)
        monkeypatch.setattr(self.enricher.time, "sleep", boom)
        with caplog.at_level("INFO", logger=self.enricher.log.name):
            assert self.enricher.run_enricher_loop(":memory:") is None
        assert any("disabled" in r.getMessage() for r in caplog.records)

    def test_success_sleeps_poll_interval_and_shares_one_client(self, monkeypatch):
        polls = self._drive(monkeypatch, [None, None])
        assert self.sleeps == [60, 60]
        assert polls[0] is polls[1] and polls[0] is not None

    def test_permanent_error_backs_off_one_hour_then_resets(self, monkeypatch, caplog):
        with caplog.at_level("WARNING", logger=self.enricher.log.name):
            self._drive(monkeypatch, [self.enricher._PermanentError("redirect"), None])
        assert self.sleeps == [3600, 60]
        assert any("permanent error" in r.getMessage() for r in caplog.records)

    def test_transient_errors_double_then_success_resets(self, monkeypatch):
        T = self.enricher._TransientError
        self._drive(monkeypatch, [T("a"), T("b"), None])
        assert self.sleeps == [120, 240, 60]

    def test_transient_backoff_is_capped_at_300s(self, monkeypatch):
        T = self.enricher._TransientError
        self._drive(monkeypatch, [T("a"), T("b"), T("c"), T("d")])
        assert self.sleeps == [120, 240, 300, 300]

    def test_unexpected_error_is_logged_and_resets_to_poll_interval(self, monkeypatch, caplog):
        T = self.enricher._TransientError
        with caplog.at_level("ERROR", logger=self.enricher.log.name):
            self._drive(monkeypatch, [T("x"), RuntimeError("bug")])
        assert self.sleeps == [120, 60]
        assert any("enricher error" in r.getMessage() for r in caplog.records)


class _MockClient:
    """Minimal mock for httpx.Client context manager."""
    def __init__(self, get_fn):
        self._get = get_fn
    def __enter__(self):
        return self
    def __exit__(self, *a):
        pass
    def get(self, *args, **kwargs):
        return self._get(*args, **kwargs)


# ---------------------------------------------------------------------------
# _poll_area — integration test with mocked HTTP
# ---------------------------------------------------------------------------

class TestPollArea:
    @pytest.fixture(autouse=True)
    def setup(self):
        from readsbstats import adsbx_enricher
        importlib.reload(adsbx_enricher)
        importlib.reload(enrichment)
        self.enricher = adsbx_enricher
        self.conn = make_db()
        yield
        self.conn.close()

    def test_poll_upserts_military_aircraft(self, monkeypatch):
        monkeypatch.setattr(
            self.enricher, "_fetch_area",
            lambda: {"ac": [
                {"hex": "aaa111", "dbFlags": 1, "r": "98+07", "t": "EF2K",
                 "desc": "Eurofighter Typhoon", "flight": "GAF123"},
                {"hex": "bbb222", "dbFlags": 0, "r": "SP-LRA", "t": "B738",
                 "desc": "Boeing 737-800"},
            ]},
        )
        count = self.enricher._poll_area(self.conn)
        assert count == 2

        row = self.conn.execute(
            "SELECT * FROM adsbx_overrides WHERE icao_hex = 'aaa111'"
        ).fetchone()
        assert row["flags"] == 1
        assert row["registration"] == "98+07"

    def test_poll_skips_empty_response(self, monkeypatch):
        monkeypatch.setattr(self.enricher, "_fetch_area", lambda: {"ac": []})
        count = self.enricher._poll_area(self.conn)
        assert count == 0

    def test_poll_transient_error_propagates(self, monkeypatch):
        def fail():
            raise self.enricher._TransientError("test")
        monkeypatch.setattr(self.enricher, "_fetch_area", fail)
        with pytest.raises(self.enricher._TransientError):
            self.enricher._poll_area(self.conn)


# ---------------------------------------------------------------------------
# start_background_enricher — feature toggle
# ---------------------------------------------------------------------------

class TestStartBackgroundEnricher:
    @pytest.fixture(autouse=True)
    def setup(self):
        from readsbstats import adsbx_enricher
        importlib.reload(adsbx_enricher)
        self.enricher = adsbx_enricher
        yield

    def test_disabled_when_not_enabled(self, monkeypatch):
        monkeypatch.setattr(config, "ADSBX_ENABLED", False)
        result = self.enricher.start_background_enricher()
        assert result is None

    def test_enabled_when_flag_set(self, monkeypatch):
        monkeypatch.setattr(config, "ADSBX_ENABLED", True)
        # Mock run_enricher_loop to avoid actual loop
        monkeypatch.setattr(self.enricher, "run_enricher_loop", lambda db_path: None)
        t = self.enricher.start_background_enricher()
        assert t is not None
        assert t.daemon is True
        assert t.name == "adsbx-enricher"
        t.join(timeout=2)

    def test_idempotent_returns_same_thread(self, monkeypatch):
        import threading
        stop = threading.Event()
        monkeypatch.setattr(config, "ADSBX_ENABLED", True)
        monkeypatch.setattr(self.enricher, "run_enricher_loop", lambda db_path: stop.wait())
        t1 = self.enricher.start_background_enricher()
        t2 = self.enricher.start_background_enricher()
        assert t1 is t2
        stop.set()
        t1.join(timeout=2)


# ---------------------------------------------------------------------------
# Collector _enrich merge — simulated
# ---------------------------------------------------------------------------

class TestCollectorEnrichMerge:
    """Verify that collector._enrich merges adsbx_overrides into aircraft_db data
    (A2611-60: exercises the real function, not a re-implemented merge)."""

    @pytest.fixture(autouse=True)
    def setup(self):
        importlib.reload(enrichment)
        self.conn = make_db()
        yield
        self.conn.close()

    def test_merge_flags_or(self):
        """ADSBx military flag should OR-merge with tar1090-db flags."""
        # tar1090-db: interesting only
        self.conn.execute(
            "INSERT INTO aircraft_db VALUES (?,?,?,?,?)",
            ("aaa111", "SP-LRA", "B738", "Boeing 737-800", 2),
        )
        # ADSBx: military
        now = int(time.time())
        self.conn.execute(
            "INSERT INTO adsbx_overrides VALUES (?,?,?,?,?,?,?)",
            ("aaa111", 1, None, None, None, now, now),
        )
        self.conn.commit()

        _reg, _typ, _desc, flags, found = collector._enrich(
            self.conn, "aaa111", None, None)
        assert flags == 3  # military(1) + interesting(2)
        assert found is True

    def test_adsbx_fills_missing_registration(self):
        """ADSBx registration/type/desc used when tar1090-db has no row."""
        now = int(time.time())
        self.conn.execute(
            "INSERT INTO adsbx_overrides VALUES (?,?,?,?,?,?,?)",
            ("aaa222", 1, "98+07", "EF2K", "Eurofighter", now, now),
        )
        self.conn.commit()

        reg, typ, desc, flags, found = collector._enrich(
            self.conn, "aaa222", None, None)
        assert (reg, typ, desc) == ("98+07", "EF2K", "Eurofighter")
        assert flags & config.FLAG_MILITARY
        assert found is True

    def test_tar1090_takes_priority_for_registration(self):
        """tar1090-db registration wins over ADSBx when both present."""
        self.conn.execute(
            "INSERT INTO aircraft_db VALUES (?,?,?,?,?)",
            ("aaa111", "SP-LRA", "B738", "Boeing 737-800", 0),
        )
        now = int(time.time())
        self.conn.execute(
            "INSERT INTO adsbx_overrides VALUES (?,?,?,?,?,?,?)",
            ("aaa111", 0, "WRONG", "WRONG", "Wrong", now, now),
        )
        self.conn.commit()

        reg, typ, desc, _flags, _found = collector._enrich(
            self.conn, "aaa111", None, None)
        assert (reg, typ, desc) == ("SP-LRA", "B738", "Boeing 737-800")  # tar1090-db wins

