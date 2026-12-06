"""A2612-11: integers past int64 must be rejected as 422 by Query/Path bounds,
not reach the SQLite bind (OverflowError -> HTTP 500).  Mirrors
tests/test_api_vdl2.py::TestQueryParamBounds for the non-VDL2 routes."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from readsbstats import cache, config, enrichment, web
from readsbstats.api import _deps
from tests._helpers import make_db

HUGE = "99999999999999999999"


@pytest.fixture()
def client(monkeypatch):
    conn = make_db()
    enrichment.clear_cache()
    monkeypatch.setattr(_deps, "_db", conn)
    monkeypatch.setattr(config, "PREWARM_MAP_CACHE", False)
    cache._cache.clear()
    with TestClient(web.app, raise_server_exceptions=True,
                    headers={"X-Requested-With": "XMLHttpRequest"}) as c:
        yield c
    conn.close()


class TestHugeIntegersAre422:
    @pytest.mark.parametrize("path", [
        "/api/flights?from={h}",
        "/api/flights?to={h}",
        "/api/flights?from=-{h}",
        "/api/flights/export.csv?from={h}",
        "/api/flights/export.csv?to={h}",
        "/api/stats?from={h}",
        "/api/stats?to={h}",
        "/api/metrics?from={h}&to={h}",
        "/api/metrics?from=-{h}",
        "/api/metrics?to={h}",
        "/api/map/snapshot?at={h}",
        "/api/flights/{h}",
        "/api/flights/{h}/positions",
        "/api/flights/{h}/positions/chart",
        "/api/flights/{h}/photo",
        "/api/flights/1/positions?offset={h}",
    ])
    def test_huge_value_is_422(self, client, path):
        assert client.get(path.format(h=HUGE)).status_code == 422

    def test_watchlist_delete_huge_id_is_422(self, client):
        assert client.delete(f"/api/watchlist/{HUGE}").status_code == 422

    def test_export_huge_from_is_422_not_empty_200(self, client):
        r = client.get(f"/api/flights/export.csv?from={2 ** 70}")
        assert r.status_code == 422


class TestCapsAreAccepted:
    @pytest.mark.parametrize("path", [
        "/api/flights?from=-10000000000&to=10000000000",
        "/api/flights/export.csv?from=-10000000000&to=10000000000",
        "/api/stats?from=-10000000000&to=10000000000",
        "/api/metrics?from=-10000000000&to=10000000000",
    ])
    def test_cap_values_ok(self, client, path):
        assert client.get(path).status_code == 200

    @pytest.mark.parametrize("path", [
        "/api/flights?from=10000000001",
        "/api/flights?from=-10000000001",
        "/api/stats?to=10000000001",
        "/api/metrics?to=10000000001",
    ])
    def test_just_over_the_cap_is_422(self, client, path):
        assert client.get(path).status_code == 422

    def test_negative_from_still_200(self, client):
        r = client.get("/api/flights?from=-86400&to=0")
        assert r.status_code == 200
        assert r.json()["total"] == 0

    def test_flight_id_cap_accepted_and_zero_rejected(self, client):
        assert client.get(f"/api/flights/{2 ** 63 - 1}").status_code == 404
        assert client.get(f"/api/flights/{2 ** 63}").status_code == 422
        assert client.get("/api/flights/0").status_code == 422
        assert client.delete(f"/api/watchlist/{2 ** 63 - 1}").status_code == 404


class TestExportFilename:
    def test_fullwidth_digits_give_ascii_filename(self, client):
        r = client.get("/api/flights/export.csv?date=２０２６-12-01")
        assert r.status_code == 200
        assert 'filename="flights_2026-12-01.csv"' in r.headers["content-disposition"]

    def test_unpadded_date_is_zero_padded(self, client):
        r = client.get("/api/flights/export.csv?date=2026-1-1")
        assert r.status_code == 200
        assert 'filename="flights_2026-01-01.csv"' in r.headers["content-disposition"]

    def test_normal_date(self, client):
        r = client.get("/api/flights/export.csv?date=2026-12-01")
        assert 'filename="flights_2026-12-01.csv"' in r.headers["content-disposition"]

    def test_no_date(self, client):
        r = client.get("/api/flights/export.csv")
        assert 'filename="flights.csv"' in r.headers["content-disposition"]
