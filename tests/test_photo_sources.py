"""Tests for photo_sources.py — shared photo lookup chain + SSRF guards."""
from __future__ import annotations

import json
import socket
import time
import urllib.error
from unittest.mock import MagicMock

import pytest

from readsbstats import database, http_safe, photo_sources
from readsbstats.photo_sources import PhotoResult


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _mock_resp(body: bytes | str, status: int = 200, url: str | None = None,
               headers: dict | None = None):
    """Minimal urllib response mock compatible with `with` blocks."""
    if isinstance(body, str):
        body = body.encode()
    mock = MagicMock()
    mock.__enter__ = lambda s: s
    mock.__exit__ = MagicMock(return_value=False)
    mock.read = MagicMock(return_value=body)
    mock.status = status
    mock.url = url
    mock.headers = headers or {}
    return mock


def _patch_opener(monkeypatch, mock_resp):
    """Patch the SSRF-safe opener factory so we don't trigger real DNS.

    Phase 9 redesign: safe_urlopen builds a fresh opener per call via
    ``http_safe._build_pinned_opener``. Stub the factory to return a
    fake opener with the desired mocked response.
    """
    def _fake_factory(parsed, target_ip, timeout):
        class _FakeOpener:
            def open(self, req, timeout=None):
                return mock_resp
        return _FakeOpener()
    monkeypatch.setattr(http_safe, "_build_pinned_opener", _fake_factory)


def _patch_validate(monkeypatch, allow=True):
    """Bypass DNS/IP checks for source-level tests; failure path tests set allow=False."""
    if allow:
        monkeypatch.setattr(http_safe, "validate_url", lambda url: None)
        import urllib.parse as _up
        monkeypatch.setattr(
            http_safe, "_resolve_and_validate",
            lambda url: (_up.urlparse(url), [
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
                 "", ("1.1.1.1", 443))
            ]),
        )
    else:
        def _reject(url):
            raise ValueError("blocked by test")
        monkeypatch.setattr(http_safe, "validate_url", _reject)
        monkeypatch.setattr(http_safe, "_resolve_and_validate", _reject)


def _patch_safe_open(monkeypatch, body, headers=None):
    """Patch _safe_open for source-fetcher unit tests."""
    if isinstance(body, str):
        body = body.encode()
    monkeypatch.setattr(
        photo_sources, "_safe_open",
        lambda url, *, timeout, max_bytes: (body, headers or {}),
    )


# ---------------------------------------------------------------------------
# SSRF primitives: alias wiring only.  The behaviour (scheme / IP-range /
# DNS / size-cap / redirect / re-validation rules) is tested once, in
# tests/test_http_safe.py.
# ---------------------------------------------------------------------------

class TestHttpSafeAliases:
    def test_aliases_are_the_http_safe_primitives(self):
        assert photo_sources._validate_url is http_safe.validate_url
        assert photo_sources._ip_is_public is http_safe._ip_is_public
        assert photo_sources._safe_open is http_safe.safe_urlopen
        assert photo_sources._NoRedirectHandler is http_safe._NoRedirectHandler

    def test_safe_open_alias_fetches_through_pinned_opener(self, monkeypatch):
        """End to end through the alias the fetchers actually call."""
        _patch_validate(monkeypatch, allow=True)
        _patch_opener(monkeypatch, _mock_resp(b"hello",
                                              headers={"Content-Type": "text/plain"}))
        body, headers = photo_sources._safe_open(
            "https://example.com/", timeout=2, max_bytes=1024,
        )
        assert body == b"hello"
        assert headers["Content-Type"] == "text/plain"


# ---------------------------------------------------------------------------
# Source fetchers — icao percent-encoding + payload parsing
# ---------------------------------------------------------------------------

class TestFetchPlanespotters:
    def test_success_returns_photo_result(self, monkeypatch):
        payload = {"photos": [{
            "thumbnail":       {"src": "https://ps.com/t.jpg"},
            "thumbnail_large": {"src": "https://ps.com/l.jpg"},
            "link":            "https://ps.com/p",
            "photographer":    "Alice",
        }]}
        _patch_safe_open(monkeypatch, json.dumps(payload))
        result = photo_sources._fetch_planespotters("aabbcc")
        assert result is not None
        assert result.thumbnail_url == "https://ps.com/t.jpg"
        assert result.large_url == "https://ps.com/l.jpg"
        assert result.link_url == "https://ps.com/p"
        assert result.photographer == "Alice"

    def test_empty_photos_returns_none(self, monkeypatch):
        _patch_safe_open(monkeypatch, json.dumps({"photos": []}))
        assert photo_sources._fetch_planespotters("aabbcc") is None

    def test_no_thumbnail_src_returns_none(self, monkeypatch):
        payload = {"photos": [{"thumbnail": {}, "link": None, "photographer": None}]}
        _patch_safe_open(monkeypatch, json.dumps(payload))
        assert photo_sources._fetch_planespotters("aabbcc") is None

    def test_icao_hex_is_percent_encoded(self, monkeypatch):
        captured = []
        def fake_open(url, *, timeout, max_bytes):
            captured.append(url)
            return json.dumps({"photos": []}).encode(), {}
        monkeypatch.setattr(photo_sources, "_safe_open", fake_open)
        photo_sources._fetch_planespotters("ab/../cd")
        assert "ab%2F..%2Fcd" in captured[0]
        assert "../" not in captured[0].split("/hex/")[-1]

    def test_network_error_propagates(self, monkeypatch):
        def _boom(url, *, timeout, max_bytes):
            raise OSError("timeout")
        monkeypatch.setattr(photo_sources, "_safe_open", _boom)
        with pytest.raises(OSError):
            photo_sources._fetch_planespotters("aabbcc")


class TestFetchAirportData:
    def test_success_returns_photo_result(self, monkeypatch):
        payload = {
            "status": 200,
            "data": [{"image": "https://ad.com/t.jpg", "link": "https://ad.com/p", "photographer": "Bob"}],
        }
        _patch_safe_open(monkeypatch, json.dumps(payload))
        result = photo_sources._fetch_airport_data("aabbcc")
        assert result is not None
        assert result.thumbnail_url == "https://ad.com/t.jpg"
        # URL doesn't have /images/aircraft/thumbnails/ so large_url
        # falls through to the same value as thumbnail.
        assert result.large_url == "https://ad.com/t.jpg"
        assert result.photographer == "Bob"

    def test_derives_full_resolution_url_from_cdn_host(self, monkeypatch):
        # Airport-data.com's API returns the thumbnail URL on a
        # /images/aircraft/thumbnails/ subpath. The full-resolution
        # image is NOT served from the same host with /thumbnails/
        # stripped (that path 404s — verified against the live API);
        # it lives on a separate CDN host: image.airport-data.com,
        # at /aircraft/<basename>. v2.9.1 follow-up fix.
        payload = {
            "status": 200,
            "data": [
                {
                    "image": (
                        "https://www.airport-data.com/images/aircraft/"
                        "thumbnails/000/281/281683.jpg"
                    ),
                    "link": "https://www.airport-data.com/aircraft/SP-LIM.html",
                    "photographer": "Photog",
                }
            ],
        }
        _patch_safe_open(monkeypatch, json.dumps(payload))
        result = photo_sources._fetch_airport_data("aabbcc")
        assert result is not None
        assert result.thumbnail_url == (
            "https://www.airport-data.com/images/aircraft/thumbnails/000/281/281683.jpg"
        )
        assert result.large_url == (
            "https://image.airport-data.com/aircraft/281683.jpg"
        )

    def test_large_url_falls_back_to_thumbnail_when_filename_unparseable(
        self, monkeypatch
    ):
        # The thumbnail URL must end in /<basename>.<ext> for us to
        # derive a CDN URL. If the API ever returns an unexpected path
        # shape, we fall back to using the thumbnail as the large URL
        # rather than constructing a 404.
        payload = {
            "status": 200,
            "data": [
                {
                    "image": "https://airport-data.com/images/aircraft/thumbnails/",
                    "link": "https://airport-data.com/aircraft/p",
                    "photographer": "X",
                }
            ],
        }
        _patch_safe_open(monkeypatch, json.dumps(payload))
        result = photo_sources._fetch_airport_data("aabbcc")
        assert result is not None
        assert result.large_url == result.thumbnail_url

    def test_status_not_200_returns_none(self, monkeypatch):
        _patch_safe_open(monkeypatch, json.dumps({"status": 404, "data": []}))
        assert photo_sources._fetch_airport_data("aabbcc") is None

    def test_empty_data_array_returns_none(self, monkeypatch):
        _patch_safe_open(monkeypatch, json.dumps({"status": 200, "data": []}))
        assert photo_sources._fetch_airport_data("aabbcc") is None

    def test_missing_image_field_returns_none(self, monkeypatch):
        _patch_safe_open(monkeypatch, json.dumps({"status": 200, "data": [{"link": "https://ad.com/p"}]}))
        assert photo_sources._fetch_airport_data("aabbcc") is None

    def test_icao_hex_is_percent_encoded(self, monkeypatch):
        captured = []
        def fake_open(url, *, timeout, max_bytes):
            captured.append(url)
            return json.dumps({"status": 200, "data": []}).encode(), {}
        monkeypatch.setattr(photo_sources, "_safe_open", fake_open)
        photo_sources._fetch_airport_data("a&b=c")
        assert "a%26b%3Dc" in captured[0]


class TestFetchHexdb:
    def test_success_returns_photo_result(self, monkeypatch):
        _patch_safe_open(monkeypatch, "https://hexdb.io/img.jpg")
        result = photo_sources._fetch_hexdb("aabbcc")
        assert result is not None
        assert result.thumbnail_url == "https://hexdb.io/img.jpg"
        assert result.large_url == "https://hexdb.io/img.jpg"

    def test_na_response_returns_none(self, monkeypatch):
        _patch_safe_open(monkeypatch, "n/a")
        assert photo_sources._fetch_hexdb("aabbcc") is None

    def test_empty_response_returns_none(self, monkeypatch):
        _patch_safe_open(monkeypatch, "")
        assert photo_sources._fetch_hexdb("aabbcc") is None

    def test_http_404_returns_none(self, monkeypatch):
        def _raise_404(url, *, timeout, max_bytes):
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        monkeypatch.setattr(photo_sources, "_safe_open", _raise_404)
        assert photo_sources._fetch_hexdb("aabbcc") is None

    def test_http_500_propagates(self, monkeypatch):
        def _raise_500(url, *, timeout, max_bytes):
            raise urllib.error.HTTPError(url, 500, "Internal Server Error", {}, None)
        monkeypatch.setattr(photo_sources, "_safe_open", _raise_500)
        with pytest.raises(urllib.error.HTTPError):
            photo_sources._fetch_hexdb("aabbcc")

    def test_icao_hex_is_percent_encoded(self, monkeypatch):
        captured = []
        def fake_open(url, *, timeout, max_bytes):
            captured.append(url)
            return b"n/a", {}
        monkeypatch.setattr(photo_sources, "_safe_open", fake_open)
        photo_sources._fetch_hexdb("../etc/passwd")
        assert "%2E%2E%2Fetc%2Fpasswd" in captured[0].upper() or "..%2Fetc%2Fpasswd" in captured[0]


# ---------------------------------------------------------------------------
# BE-17 — per-source CDN host allowlist (log-only by default, enforce opt-in)
# ---------------------------------------------------------------------------

class TestHostAllowlist:
    PS_GOOD = {"photos": [{
        "thumbnail":       {"src": "https://t.plnspttrs.net/abc/t.jpg"},
        "thumbnail_large": {"src": "https://t.plnspttrs.net/abc/l.jpg"},
        "link":            "https://www.planespotters.net/photo/123",
        "photographer":    "Alice",
    }]}
    PS_BAD_HOST = {"photos": [{
        "thumbnail":       {"src": "https://evil.example.com/t.jpg"},
        "thumbnail_large": {"src": "https://evil.example.com/l.jpg"},
        "link":            "https://evil.example.com/p",
        "photographer":    "Mallory",
    }]}

    def test_good_host_passes_clean_no_warning(self, monkeypatch, caplog):
        monkeypatch.setattr(photo_sources, "_HOST_ENFORCE", True)
        _patch_safe_open(monkeypatch, json.dumps(self.PS_GOOD))
        with caplog.at_level("WARNING", logger="photo_sources"):
            result = photo_sources._fetch_planespotters("aabbcc")
        assert result is not None
        assert result.thumbnail_url == "https://t.plnspttrs.net/abc/t.jpg"
        assert not [r for r in caplog.records if "off-allowlist" in r.getMessage()]

    def test_bad_host_logged_but_kept_in_log_only_mode(self, monkeypatch, caplog):
        # Default release behaviour: observe, don't drop. The URL survives so a
        # legitimate-but-unenumerated CDN host isn't silently lost.
        monkeypatch.setattr(photo_sources, "_HOST_ENFORCE", False)
        _patch_safe_open(monkeypatch, json.dumps(self.PS_BAD_HOST))
        with caplog.at_level("WARNING", logger="photo_sources"):
            result = photo_sources._fetch_planespotters("aabbcc")
        assert result is not None
        assert result.thumbnail_url == "https://evil.example.com/t.jpg"
        assert [r for r in caplog.records if "off-allowlist" in r.getMessage()]

    def test_bad_thumbnail_host_rejected_when_enforced(self, monkeypatch):
        # A bad *thumbnail* host makes the whole result unusable → None, so the
        # chain falls through to the next source and nothing is cached.
        monkeypatch.setattr(photo_sources, "_HOST_ENFORCE", True)
        _patch_safe_open(monkeypatch, json.dumps(self.PS_BAD_HOST))
        assert photo_sources._fetch_planespotters("aabbcc") is None

    def test_bad_large_and_link_nulled_when_enforced_thumbnail_ok(
        self, monkeypatch
    ):
        payload = {"photos": [{
            "thumbnail":       {"src": "https://t.plnspttrs.net/abc/t.jpg"},
            "thumbnail_large": {"src": "https://evil.example.com/l.jpg"},
            "link":            "https://evil.example.com/p",
            "photographer":    "Alice",
        }]}
        monkeypatch.setattr(photo_sources, "_HOST_ENFORCE", True)
        _patch_safe_open(monkeypatch, json.dumps(payload))
        result = photo_sources._fetch_planespotters("aabbcc")
        assert result is not None
        assert result.thumbnail_url == "https://t.plnspttrs.net/abc/t.jpg"
        assert result.large_url is None
        assert result.link_url is None

    def test_airport_data_cdn_host_allowed(self, monkeypatch, caplog):
        payload = {"status": 200, "data": [{
            "image": ("https://www.airport-data.com/images/aircraft/"
                      "thumbnails/000/281/281683.jpg"),
            "link": "https://www.airport-data.com/aircraft/SP.html",
            "photographer": "Bob",
        }]}
        monkeypatch.setattr(photo_sources, "_HOST_ENFORCE", True)
        _patch_safe_open(monkeypatch, json.dumps(payload))
        with caplog.at_level("WARNING", logger="photo_sources"):
            result = photo_sources._fetch_airport_data("aabbcc")
        # Derived large URL lives on image.airport-data.com — also allowed.
        assert result is not None
        assert result.large_url == "https://image.airport-data.com/aircraft/281683.jpg"
        assert not [r for r in caplog.records if "off-allowlist" in r.getMessage()]

    def test_hexdb_own_host_allowed_under_enforcement(self, monkeypatch):
        monkeypatch.setattr(photo_sources, "_HOST_ENFORCE", True)
        _patch_safe_open(monkeypatch, "https://hexdb.io/img.jpg")
        result = photo_sources._fetch_hexdb("aabbcc")
        assert result is not None
        assert result.thumbnail_url == "https://hexdb.io/img.jpg"

    def test_enforced_bad_host_not_persisted_to_photos(self, monkeypatch):
        # End-to-end: a bad-host provider response must not write a positive
        # row into the photos cache (pre-cache rejection).
        monkeypatch.setattr(photo_sources, "_HOST_ENFORCE", True)
        # Every source returns a bad-host thumbnail → all rejected → miss.
        _patch_safe_open(monkeypatch, json.dumps(self.PS_BAD_HOST))
        monkeypatch.setattr(photo_sources, "SOURCES", [photo_sources._fetch_planespotters])
        conn = database.connect(":memory:")
        conn.executescript(database.DDL)
        result, is_type = photo_sources.resolve_photo(conn, "aabbcc", None)
        assert result is None
        row = conn.execute(
            "SELECT thumbnail_url FROM photos WHERE icao_hex = ?", ("aabbcc",)
        ).fetchone()
        # Negative cache row written (confirmed miss), thumbnail NULL.
        assert row is not None and row["thumbnail_url"] is None
        conn.close()


# ---------------------------------------------------------------------------
# _fetch_wikipedia_type — Wikipedia opensearch → REST summary
# ---------------------------------------------------------------------------

def _patch_safe_open_seq(monkeypatch, responses):
    """Patch _safe_open with a sequence of (body | Exception) responses.

    Each call pops the next item.  Bytes/str are returned as body; an
    Exception instance is raised.  Records (url, extra_headers) in `calls`.
    """
    seq = list(responses)
    calls = []

    def fake(url, *, timeout, max_bytes, extra_headers=None):
        calls.append((url, extra_headers))
        item = seq.pop(0)
        if isinstance(item, BaseException):
            raise item
        body = item.encode() if isinstance(item, str) else item
        return body, {}

    monkeypatch.setattr(photo_sources, "_safe_open", fake)
    return calls


class TestFetchWikipediaType:
    OPEN_HIT = json.dumps([
        "Boeing 737-800",
        ["Boeing 737 Next Generation"],
        [""],
        ["https://en.wikipedia.org/wiki/Boeing_737_Next_Generation"],
    ])
    SUMMARY_HIT = json.dumps({
        "type": "standard",
        "title": "Boeing 737 Next Generation",
        "thumbnail":     {"source": "https://upload.wikimedia.org/wikipedia/commons/thumb/x/y/img.jpg/330px-img.jpg",
                          "width": 330, "height": 186},
        "originalimage": {"source": "https://upload.wikimedia.org/wikipedia/commons/thumb/x/y/img.jpg/3840px-img.jpg",
                          "width": 3840, "height": 2160},
        "content_urls": {"desktop": {"page": "https://en.wikipedia.org/wiki/Boeing_737_Next_Generation"}},
    })

    def test_empty_type_desc_returns_none_without_http(self, monkeypatch):
        calls = _patch_safe_open_seq(monkeypatch, [])
        assert photo_sources._fetch_wikipedia_type("") is None
        assert calls == []

    def test_whitespace_type_desc_returns_none_without_http(self, monkeypatch):
        calls = _patch_safe_open_seq(monkeypatch, [])
        assert photo_sources._fetch_wikipedia_type("   \t\n  ") is None
        assert calls == []

    def test_none_type_desc_returns_none_without_http(self, monkeypatch):
        calls = _patch_safe_open_seq(monkeypatch, [])
        assert photo_sources._fetch_wikipedia_type(None) is None  # type: ignore[arg-type]
        assert calls == []

    def test_opensearch_empty_returns_none(self, monkeypatch):
        empty = json.dumps(["Foo", [], [], []])
        calls = _patch_safe_open_seq(monkeypatch, [empty])
        assert photo_sources._fetch_wikipedia_type("BOEING 737-800") is None
        # Only the opensearch hop should fire.
        assert len(calls) == 1

    def test_opensearch_then_summary_success(self, monkeypatch):
        calls = _patch_safe_open_seq(monkeypatch, [self.OPEN_HIT, self.SUMMARY_HIT])
        result = photo_sources._fetch_wikipedia_type("BOEING 737-800")
        assert result is not None
        assert result.thumbnail_url.startswith("https://upload.wikimedia.org/")
        assert "330px" in result.thumbnail_url
        assert result.large_url is not None and "3840px" in result.large_url
        assert result.link_url == "https://en.wikipedia.org/wiki/Boeing_737_Next_Generation"
        assert result.photographer == "Wikipedia"
        assert len(calls) == 2

    def test_summary_disambiguation_returns_none(self, monkeypatch):
        disambig = json.dumps({
            "type": "disambiguation",
            "title": "Boeing 737",
            "thumbnail": {"source": "https://upload.wikimedia.org/x.jpg"},
        })
        _patch_safe_open_seq(monkeypatch, [self.OPEN_HIT, disambig])
        assert photo_sources._fetch_wikipedia_type("Boeing 737") is None

    def test_summary_missing_thumbnail_returns_none(self, monkeypatch):
        no_thumb = json.dumps({"type": "standard", "title": "Foo"})
        _patch_safe_open_seq(monkeypatch, [self.OPEN_HIT, no_thumb])
        assert photo_sources._fetch_wikipedia_type("Foo") is None

    def test_summary_404_returns_none(self, monkeypatch):
        err = urllib.error.HTTPError("https://en.wikipedia.org/", 404, "Not Found", {}, None)
        _patch_safe_open_seq(monkeypatch, [self.OPEN_HIT, err])
        assert photo_sources._fetch_wikipedia_type("Nonexistent") is None

    def test_summary_500_propagates(self, monkeypatch):
        err = urllib.error.HTTPError("https://en.wikipedia.org/", 500, "Server Error", {}, None)
        _patch_safe_open_seq(monkeypatch, [self.OPEN_HIT, err])
        with pytest.raises(urllib.error.HTTPError):
            photo_sources._fetch_wikipedia_type("BOEING 737-800")

    def test_opensearch_oserror_propagates(self, monkeypatch):
        _patch_safe_open_seq(monkeypatch, [OSError("timeout")])
        with pytest.raises(OSError):
            photo_sources._fetch_wikipedia_type("BOEING 737-800")

    def test_originalimage_missing_falls_back_to_thumbnail(self, monkeypatch):
        only_thumb = json.dumps({
            "type": "standard",
            "thumbnail": {"source": "https://upload.wikimedia.org/x.jpg"},
            "content_urls": {"desktop": {"page": "https://en.wikipedia.org/wiki/X"}},
        })
        _patch_safe_open_seq(monkeypatch, [self.OPEN_HIT, only_thumb])
        result = photo_sources._fetch_wikipedia_type("X")
        assert result is not None
        assert result.thumbnail_url == result.large_url == "https://upload.wikimedia.org/x.jpg"

    def test_type_desc_is_percent_encoded(self, monkeypatch):
        empty = json.dumps(["Foo", [], [], []])
        calls = _patch_safe_open_seq(monkeypatch, [empty])
        photo_sources._fetch_wikipedia_type("A330-200F & Friends")
        url, _ = calls[0]
        # Spaces and `&` must be encoded.
        assert "%20" in url and "%26" in url
        assert " " not in url
        assert "&Friends" not in url

    def test_summary_title_uses_underscores(self, monkeypatch):
        calls = _patch_safe_open_seq(monkeypatch, [self.OPEN_HIT, self.SUMMARY_HIT])
        photo_sources._fetch_wikipedia_type("BOEING 737-800")
        # Second call is the summary endpoint — title path uses underscores.
        url, _ = calls[1]
        assert "/page/summary/Boeing_737_Next_Generation" in url

    def test_user_agent_header_sent(self, monkeypatch):
        calls = _patch_safe_open_seq(monkeypatch, [self.OPEN_HIT, self.SUMMARY_HIT])
        photo_sources._fetch_wikipedia_type("BOEING 737-800")
        for _, headers in calls:
            assert headers is not None
            assert "User-Agent" in headers
            assert "readsbstats" in headers["User-Agent"]
            assert "Wikipedia" in headers["User-Agent"]

    def test_opensearch_returns_non_list_returns_none(self, monkeypatch):
        # Wikipedia error envelopes look like {"error": {...}} — not a list.
        envelope = json.dumps({"error": {"code": "bad-param"}})
        _patch_safe_open_seq(monkeypatch, [envelope])
        assert photo_sources._fetch_wikipedia_type("Foo") is None

    def test_opensearch_titles_not_a_list_returns_none(self, monkeypatch):
        # arr is a list but arr[1] is the wrong shape (e.g. None).
        weird = json.dumps(["query", None, [], []])
        _patch_safe_open_seq(monkeypatch, [weird])
        assert photo_sources._fetch_wikipedia_type("Foo") is None

    def test_opensearch_title_not_a_string_returns_none(self, monkeypatch):
        weird = json.dumps(["query", [123], ["d"], ["u"]])
        _patch_safe_open_seq(monkeypatch, [weird])
        assert photo_sources._fetch_wikipedia_type("Foo") is None

    def test_summary_returns_non_dict_returns_none(self, monkeypatch):
        _patch_safe_open_seq(monkeypatch, [self.OPEN_HIT, json.dumps(["unexpected"])])
        assert photo_sources._fetch_wikipedia_type("Foo") is None

    def test_summary_400_returns_none(self, monkeypatch):
        err = urllib.error.HTTPError("https://en.wikipedia.org/", 400, "Bad Request", {}, None)
        _patch_safe_open_seq(monkeypatch, [self.OPEN_HIT, err])
        assert photo_sources._fetch_wikipedia_type("Foo") is None

    def test_summary_410_returns_none(self, monkeypatch):
        err = urllib.error.HTTPError("https://en.wikipedia.org/", 410, "Gone", {}, None)
        _patch_safe_open_seq(monkeypatch, [self.OPEN_HIT, err])
        assert photo_sources._fetch_wikipedia_type("Foo") is None

    def test_summary_429_propagates(self, monkeypatch):
        err = urllib.error.HTTPError("https://en.wikipedia.org/", 429, "Too Many Requests", {}, None)
        _patch_safe_open_seq(monkeypatch, [self.OPEN_HIT, err])
        with pytest.raises(urllib.error.HTTPError):
            photo_sources._fetch_wikipedia_type("Foo")

    def test_thumbnail_on_unexpected_host_rejected(self, monkeypatch):
        bad_host = json.dumps({
            "type": "standard",
            "thumbnail": {"source": "https://evil.example.com/img.jpg"},
            "originalimage": {"source": "https://evil.example.com/img.jpg"},
            "content_urls": {"desktop": {"page": "https://en.wikipedia.org/wiki/Foo"}},
        })
        _patch_safe_open_seq(monkeypatch, [self.OPEN_HIT, bad_host])
        assert photo_sources._fetch_wikipedia_type("Foo") is None

    def test_thumbnail_http_scheme_rejected(self, monkeypatch):
        http_host = json.dumps({
            "type": "standard",
            "thumbnail": {"source": "http://upload.wikimedia.org/x.jpg"},
            "content_urls": {"desktop": {"page": "https://en.wikipedia.org/wiki/Foo"}},
        })
        _patch_safe_open_seq(monkeypatch, [self.OPEN_HIT, http_host])
        assert photo_sources._fetch_wikipedia_type("Foo") is None

    def test_link_on_unexpected_host_dropped_but_photo_kept(self, monkeypatch):
        # If only the page link points off-host, drop the link but still keep
        # the photo (image host is the security-critical field).
        weird_link = json.dumps({
            "type": "standard",
            "thumbnail": {"source": "https://upload.wikimedia.org/x.jpg"},
            "originalimage": {"source": "https://upload.wikimedia.org/x-large.jpg"},
            "content_urls": {"desktop": {"page": "https://malicious.example/whatever"}},
        })
        _patch_safe_open_seq(monkeypatch, [self.OPEN_HIT, weird_link])
        result = photo_sources._fetch_wikipedia_type("Foo")
        assert result is not None
        assert result.thumbnail_url == "https://upload.wikimedia.org/x.jpg"
        assert result.link_url is None

    def test_originalimage_off_host_falls_back_to_thumbnail(self, monkeypatch):
        mixed = json.dumps({
            "type": "standard",
            "thumbnail":     {"source": "https://upload.wikimedia.org/thumb.jpg"},
            "originalimage": {"source": "https://evil.example.com/full.jpg"},
            "content_urls":  {"desktop": {"page": "https://en.wikipedia.org/wiki/Foo"}},
        })
        _patch_safe_open_seq(monkeypatch, [self.OPEN_HIT, mixed])
        result = photo_sources._fetch_wikipedia_type("Foo")
        assert result is not None
        assert result.thumbnail_url == "https://upload.wikimedia.org/thumb.jpg"
        assert result.large_url == "https://upload.wikimedia.org/thumb.jpg"  # falls back


class TestUrlHostMatches:
    def test_matches_allowed_host(self):
        assert photo_sources._url_host_matches(
            "https://upload.wikimedia.org/x.jpg", ("upload.wikimedia.org",))

    def test_rejects_unknown_host(self):
        assert not photo_sources._url_host_matches(
            "https://evil.example.com/x.jpg", ("upload.wikimedia.org",))

    def test_rejects_http_scheme(self):
        assert not photo_sources._url_host_matches(
            "http://upload.wikimedia.org/x.jpg", ("upload.wikimedia.org",))

    def test_rejects_empty(self):
        assert not photo_sources._url_host_matches("", ("upload.wikimedia.org",))
        assert not photo_sources._url_host_matches(None, ("upload.wikimedia.org",))


class TestHostSuffixMatches:
    """A2612-46.5: _host_suffix_matches edge cases against the real suffix list."""

    SUF = photo_sources._PLANESPOTTERS_HOSTS   # ("plnspttrs.net", "planespotters.net")

    @pytest.mark.parametrize("url", [
        "https://t.plnspttrs.net/x.jpg",            # subdomain
        "https://plnspttrs.net/x.jpg",              # exact host
        "https://a.b.planespotters.net/x.jpg",      # deeper subdomain
        "https://T.PLNSPTTRS.NET/x.jpg",            # uppercase host
        "https://t.plnspttrs.net:8443/x.jpg",       # port is not part of hostname
        "https://user@t.plnspttrs.net/x.jpg",       # userinfo is not part of hostname
        "https://user:pw@t.plnspttrs.net:443/x.jpg",
    ])
    def test_allowed(self, url):
        assert photo_sources._host_suffix_matches(url, self.SUF) is True

    @pytest.mark.parametrize("url", [
        "https://evilplnspttrs.net/x",              # lookalike: suffix without dot boundary
        "https://notplanespotters.net/x",
        "https://plnspttrs.net.evil.com/x",         # allowed name as a prefix label
        "https://t.plnspttrs.net@evil.com/x",       # allowed name only in userinfo
        "http://t.plnspttrs.net/x",                 # wrong scheme
        "ftp://t.plnspttrs.net/x",
        "//t.plnspttrs.net/x",                      # scheme-relative: no scheme
        "https:///x",                               # no host
        "https://[::1/x",                           # unparseable (ValueError)
        "not a url",
    ])
    def test_rejected(self, url):
        assert photo_sources._host_suffix_matches(url, self.SUF) is False

    def test_empty_and_none_match_by_contract(self):
        # Nothing to render => allowed (the API boundary only strips real URLs).
        assert photo_sources._host_suffix_matches("", self.SUF) is True
        assert photo_sources._host_suffix_matches(None, self.SUF) is True

    def test_public_wrappers_use_real_lists(self):
        assert photo_sources.is_photo_image_url_allowed("https://t.plnspttrs.net/x.jpg")
        assert not photo_sources.is_photo_image_url_allowed("https://evilplnspttrs.net/x.jpg")
        assert not photo_sources.is_photo_image_url_allowed("http://t.plnspttrs.net/x.jpg")
        assert photo_sources.is_photo_link_url_allowed("https://en.wikipedia.org/wiki/X")
        assert not photo_sources.is_photo_image_url_allowed("https://en.wikipedia.org/wiki/X")


# ---------------------------------------------------------------------------
# fetch_photo — chain behaviour
# ---------------------------------------------------------------------------

class TestFetchPhoto:
    def test_planespotters_hit_returns_immediately(self, monkeypatch):
        calls = []
        ps_result = PhotoResult(thumbnail_url="https://ps.com/t.jpg")
        monkeypatch.setattr(photo_sources, "SOURCES", [
            lambda h: (calls.append("ps") or ps_result),
            lambda h: (calls.append("ad") or None),
            lambda h: (calls.append("hx") or None),
        ])
        result = photo_sources.fetch_photo("aabbcc")
        assert result is ps_result
        assert calls == ["ps"]

    def test_falls_through_to_airport_data(self, monkeypatch):
        ad_result = PhotoResult(thumbnail_url="https://ad.com/t.jpg")
        monkeypatch.setattr(photo_sources, "SOURCES", [
            lambda h: None,
            lambda h: ad_result,
            lambda h: None,
        ])
        assert photo_sources.fetch_photo("aabbcc") is ad_result

    def test_falls_through_to_hexdb(self, monkeypatch):
        hx_result = PhotoResult(thumbnail_url="https://hexdb.io/img.jpg")
        monkeypatch.setattr(photo_sources, "SOURCES", [
            lambda h: None,
            lambda h: None,
            lambda h: hx_result,
        ])
        assert photo_sources.fetch_photo("aabbcc") is hx_result

    def test_all_fail_returns_none(self, monkeypatch):
        monkeypatch.setattr(photo_sources, "SOURCES", [
            lambda h: None, lambda h: None, lambda h: None,
        ])
        assert photo_sources.fetch_photo("aabbcc") is None

    def test_source_exception_skips_to_next(self, monkeypatch):
        ad_result = PhotoResult(thumbnail_url="https://ad.com/t.jpg")
        def boom(h): raise OSError("network")
        monkeypatch.setattr(photo_sources, "SOURCES", [
            boom, lambda h: ad_result, lambda h: None,
        ])
        assert photo_sources.fetch_photo("aabbcc") is ad_result

    def test_all_raise_returns_none(self, monkeypatch):
        def boom(h): raise OSError("network")
        monkeypatch.setattr(photo_sources, "SOURCES", [boom, boom, boom])
        assert photo_sources.fetch_photo("aabbcc") is None

    def test_sources_called_with_icao_hex(self, monkeypatch):
        received = []
        monkeypatch.setattr(photo_sources, "SOURCES", [
            lambda h: received.append(h) or None,
        ])
        photo_sources.fetch_photo("abc123")
        assert received == ["abc123"]


# ---------------------------------------------------------------------------
# resolve_photo — shared lookup ladder
# ---------------------------------------------------------------------------

class TestResolvePhoto:
    @pytest.fixture(autouse=True)
    def setup(self, tmp_path, monkeypatch):
        # Existing tests expect step 5 (probe) failure to land in the negative
        # cache.  The new Wikipedia step would otherwise hit the network, so
        # disable it by default here.  Tests that exercise Wikipedia opt in
        # via their own monkeypatch.
        monkeypatch.setattr(photo_sources, "_WIKIPEDIA_ENABLED", False)
        db_path = str(tmp_path / "test.db")
        conn = database.connect(db_path)
        conn.executescript(database.DDL)
        database._migrate(conn)
        self.conn = conn
        yield
        conn.close()

    def _now(self) -> int:
        return int(time.time())

    # A2612-46.7: cache TTL boundary. The clock is frozen on the photo_sources
    # module only (not the global time module). A row is fresh iff
    # fetched_at > now - cache_seconds, so fetched_at == cutoff is stale.
    _T = 1_800_000_000
    _TTL = 1000

    def _freeze(self, monkeypatch):
        import types
        monkeypatch.setattr(photo_sources, "time", types.SimpleNamespace(
            time=lambda: self._T, monotonic=time.monotonic))

    def test_specific_cache_row_at_cutoff_is_stale(self, monkeypatch):
        self._freeze(monkeypatch)
        self.conn.execute(
            "INSERT INTO photos VALUES ('abc123', 'https://ps.com/old.jpg', NULL, NULL, NULL, ?)",
            (self._T - self._TTL,),
        )
        self.conn.commit()
        called = []
        photo_sources.resolve_photo(
            self.conn, "abc123", None, cache_seconds=self._TTL,
            fetcher=lambda h: called.append(h) or None,
        )
        assert called == ["abc123"]

    def test_specific_cache_row_one_second_inside_ttl_is_hit(self, monkeypatch):
        self._freeze(monkeypatch)
        self.conn.execute(
            "INSERT INTO photos VALUES ('abc123', 'https://ps.com/new.jpg', NULL, NULL, NULL, ?)",
            (self._T - self._TTL + 1,),
        )
        self.conn.commit()
        called = []
        result, is_type = photo_sources.resolve_photo(
            self.conn, "abc123", None, cache_seconds=self._TTL,
            fetcher=lambda h: called.append(h) or None,
        )
        assert called == []
        assert result["thumbnail_url"] == "https://ps.com/new.jpg"
        assert is_type is False

    def test_type_cache_row_at_cutoff_is_stale(self, monkeypatch):
        self._freeze(monkeypatch)
        self.conn.execute(
            "INSERT INTO type_photos VALUES ('B738', 'https://ps.com/old.jpg', NULL, NULL, NULL, ?)",
            (self._T - self._TTL,),
        )
        self.conn.commit()
        called = []
        result, _ = photo_sources.resolve_photo(
            self.conn, "abc123", "B738", cache_seconds=self._TTL,
            fetcher=lambda h: called.append(h) or None,
        )
        assert called == ["abc123"]
        assert result is None or result["thumbnail_url"] != "https://ps.com/old.jpg"

    def test_type_cache_row_one_second_inside_ttl_is_hit(self, monkeypatch):
        self._freeze(monkeypatch)
        self.conn.execute(
            "INSERT INTO type_photos VALUES ('B738', 'https://ps.com/new.jpg', NULL, NULL, NULL, ?)",
            (self._T - self._TTL + 1,),
        )
        self.conn.commit()
        called = []
        result, is_type = photo_sources.resolve_photo(
            self.conn, "abc123", "B738", cache_seconds=self._TTL,
            fetcher=lambda h: called.append(h) or None,
        )
        assert called == []
        assert result["thumbnail_url"] == "https://ps.com/new.jpg"
        assert is_type is True

    def test_specific_cache_hit_returns_url(self):
        now = self._now()
        self.conn.execute(
            "INSERT INTO photos VALUES ('abc123', 'https://ps.com/t.jpg', NULL, NULL, NULL, ?)",
            (now,),
        )
        self.conn.commit()
        called = []
        result, is_type = photo_sources.resolve_photo(
            self.conn, "abc123", "B738",
            fetcher=lambda h: called.append(h) or None,
        )
        assert result["thumbnail_url"] == "https://ps.com/t.jpg"
        assert is_type is False
        assert called == []

    def test_specific_negative_cache_returns_none(self):
        now = self._now()
        self.conn.execute(
            "INSERT INTO photos VALUES ('abc123', NULL, NULL, NULL, NULL, ?)",
            (now,),
        )
        self.conn.commit()
        called = []
        result, is_type = photo_sources.resolve_photo(
            self.conn, "abc123", "B738",
            fetcher=lambda h: called.append(h) or None,
        )
        assert result is None and is_type is False
        assert called == []

    def test_type_cache_hit_returns_type_photo(self):
        now = self._now()
        self.conn.execute(
            "INSERT INTO type_photos VALUES ('B738', 'https://ps.com/b738.jpg', NULL, NULL, NULL, ?)",
            (now,),
        )
        self.conn.commit()
        result, is_type = photo_sources.resolve_photo(
            self.conn, "abc123", "B738", fetcher=lambda h: None,
        )
        assert result["thumbnail_url"] == "https://ps.com/b738.jpg"
        assert is_type is True

    def test_join_finds_cached_photo_for_type(self):
        now = self._now()
        self.conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, type_desc, flags) "
            "VALUES ('aabbcc', 'G-ABCD', 'B738', 'Boeing 737-800', 0)"
        )
        self.conn.execute(
            "INSERT INTO photos VALUES ('aabbcc', 'https://ps.com/other.jpg', NULL, NULL, NULL, ?)",
            (now,),
        )
        self.conn.commit()
        called = []
        result, is_type = photo_sources.resolve_photo(
            self.conn, "abc123", "B738",
            fetcher=lambda h: called.append(h) or None,
        )
        assert result["thumbnail_url"] == "https://ps.com/other.jpg"
        assert is_type is True
        assert called == []
        # And the JOIN result was promoted to type_photos cache
        row = self.conn.execute(
            "SELECT thumbnail_url FROM type_photos WHERE type_code='B738'"
        ).fetchone()
        assert row and row[0] == "https://ps.com/other.jpg"

    def test_specific_fetch_succeeds(self):
        result, is_type = photo_sources.resolve_photo(
            self.conn, "abc123", None,
            fetcher=lambda h: PhotoResult(thumbnail_url="https://ps.com/sp.jpg",
                                          large_url="https://ps.com/l.jpg"),
        )
        assert result["thumbnail_url"] == "https://ps.com/sp.jpg"
        assert result["large_url"] == "https://ps.com/l.jpg"
        assert is_type is False
        # cached
        row = self.conn.execute(
            "SELECT thumbnail_url FROM photos WHERE icao_hex='abc123'"
        ).fetchone()
        assert row[0] == "https://ps.com/sp.jpg"

    def test_probe_succeeds_when_specific_fails(self):
        self.conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, type_desc, flags) "
            "VALUES ('probe01', 'G-PRB', 'EF2K', 'Eurofighter Typhoon', 1)"
        )
        self.conn.commit()
        seen = []
        def fake_fetch(h):
            seen.append(h)
            return PhotoResult(thumbnail_url="https://ps.com/ef2k.jpg") if h == "probe01" else None
        result, is_type = photo_sources.resolve_photo(
            self.conn, "abc123", "EF2K", fetcher=fake_fetch,
        )
        assert result["thumbnail_url"] == "https://ps.com/ef2k.jpg"
        assert is_type is True
        assert seen == ["abc123", "probe01"]
        # Both specific (probe) and type cached
        row = self.conn.execute(
            "SELECT thumbnail_url FROM type_photos WHERE type_code='EF2K'"
        ).fetchone()
        assert row[0] == "https://ps.com/ef2k.jpg"

    def test_all_fail_caches_negatives(self):
        self.conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, type_desc, flags) "
            "VALUES ('probe01', 'G-PRB', 'EF2K', 'Eurofighter Typhoon', 1)"
        )
        self.conn.commit()
        result, is_type = photo_sources.resolve_photo(
            self.conn, "abc123", "EF2K", fetcher=lambda h: None,
        )
        assert result is None and is_type is False
        p_row = self.conn.execute(
            "SELECT thumbnail_url FROM photos WHERE icao_hex='abc123'"
        ).fetchone()
        t_row = self.conn.execute(
            "SELECT thumbnail_url FROM type_photos WHERE type_code='EF2K'"
        ).fetchone()
        assert p_row[0] is None
        assert t_row[0] is None

    def test_no_type_code_skips_type_paths(self):
        result, is_type = photo_sources.resolve_photo(
            self.conn, "abc123", None, fetcher=lambda h: None,
        )
        assert result is None and is_type is False
        # No type_photos row should be written when type_code is None
        assert self.conn.execute("SELECT COUNT(*) FROM type_photos").fetchone()[0] == 0

    # ----- Wikipedia step 6 -------------------------------------------------

    def test_wikipedia_fallback_used_when_probe_fails(self, monkeypatch):
        monkeypatch.setattr(photo_sources, "_WIKIPEDIA_ENABLED", True)
        self.conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, type_desc, flags) "
            "VALUES ('probe01', 'G-PRB', 'C152', 'Cessna 152', 0)"
        )
        self.conn.commit()
        wiki_called = []
        def fake_wiki(desc):
            wiki_called.append(desc)
            return PhotoResult(
                thumbnail_url="https://upload.wikimedia.org/c152-thumb.jpg",
                large_url="https://upload.wikimedia.org/c152-large.jpg",
                link_url="https://en.wikipedia.org/wiki/Cessna_152",
                photographer="Wikipedia",
            )
        monkeypatch.setattr(photo_sources, "_fetch_wikipedia_type", fake_wiki)
        result, is_type = photo_sources.resolve_photo(
            self.conn, "abc123", "C152", fetcher=lambda h: None,
        )
        assert is_type is True
        assert result["thumbnail_url"] == "https://upload.wikimedia.org/c152-thumb.jpg"
        assert result["photographer"] == "Wikipedia"
        assert result["link_url"].startswith("https://en.wikipedia.org/")
        assert wiki_called == ["Cessna 152"]
        # type_photos row was written from the Wikipedia hit
        row = self.conn.execute(
            "SELECT photographer, thumbnail_url FROM type_photos WHERE type_code='C152'"
        ).fetchone()
        assert row["photographer"] == "Wikipedia"
        assert row["thumbnail_url"] == "https://upload.wikimedia.org/c152-thumb.jpg"

    def test_wikipedia_disabled_skips_step_6(self, monkeypatch):
        monkeypatch.setattr(photo_sources, "_WIKIPEDIA_ENABLED", False)
        self.conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, type_desc, flags) "
            "VALUES ('probe01', 'G-PRB', 'C152', 'Cessna 152', 0)"
        )
        self.conn.commit()
        wiki_called = []
        def fake_wiki(desc):
            wiki_called.append(desc)
            return PhotoResult(thumbnail_url="https://upload.wikimedia.org/c152.jpg",
                               photographer="Wikipedia")
        monkeypatch.setattr(photo_sources, "_fetch_wikipedia_type", fake_wiki)
        result, is_type = photo_sources.resolve_photo(
            self.conn, "abc123", "C152", fetcher=lambda h: None,
        )
        assert result is None and is_type is False
        assert wiki_called == []  # never invoked
        # Negative cache row written
        row = self.conn.execute(
            "SELECT thumbnail_url FROM type_photos WHERE type_code='C152'"
        ).fetchone()
        assert row[0] is None

    def test_wikipedia_miss_writes_negative_type_cache(self, monkeypatch):
        monkeypatch.setattr(photo_sources, "_WIKIPEDIA_ENABLED", True)
        self.conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, type_desc, flags) "
            "VALUES ('probe01', 'G-PRB', 'C152', 'Cessna 152', 0)"
        )
        self.conn.commit()
        monkeypatch.setattr(photo_sources, "_fetch_wikipedia_type", lambda desc: None)
        result, is_type = photo_sources.resolve_photo(
            self.conn, "abc123", "C152", fetcher=lambda h: None,
        )
        assert result is None and is_type is False
        row = self.conn.execute(
            "SELECT thumbnail_url FROM type_photos WHERE type_code='C152'"
        ).fetchone()
        assert row[0] is None

    def test_wikipedia_skipped_when_type_desc_blank(self, monkeypatch):
        monkeypatch.setattr(photo_sources, "_WIKIPEDIA_ENABLED", True)
        self.conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, type_desc, flags) "
            "VALUES ('probe01', 'G-PRB', 'WEIRD', '', 0)"
        )
        self.conn.commit()
        wiki = MagicMock()
        monkeypatch.setattr(photo_sources, "_fetch_wikipedia_type", wiki)
        result, _is_type = photo_sources.resolve_photo(
            self.conn, "abc123", "WEIRD", fetcher=lambda h: None,
        )
        assert result is None
        wiki.assert_not_called()

    def test_wikipedia_skipped_when_no_aircraft_db_row(self, monkeypatch):
        monkeypatch.setattr(photo_sources, "_WIKIPEDIA_ENABLED", True)
        wiki = MagicMock()
        monkeypatch.setattr(photo_sources, "_fetch_wikipedia_type", wiki)
        result, _is_type = photo_sources.resolve_photo(
            self.conn, "abc123", "C152", fetcher=lambda h: None,
        )
        assert result is None
        wiki.assert_not_called()
        # type_photos negative row still written
        row = self.conn.execute(
            "SELECT thumbnail_url FROM type_photos WHERE type_code='C152'"
        ).fetchone()
        assert row is not None and row[0] is None

    def test_wikipedia_exception_does_not_write_negative_type_row(self, monkeypatch):
        monkeypatch.setattr(photo_sources, "_WIKIPEDIA_ENABLED", True)
        self.conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, type_desc, flags) "
            "VALUES ('probe01', 'G-PRB', 'C152', 'Cessna 152', 0)"
        )
        self.conn.commit()
        def explode(desc):
            raise OSError("network down")
        monkeypatch.setattr(photo_sources, "_fetch_wikipedia_type", explode)
        result, is_type = photo_sources.resolve_photo(
            self.conn, "abc123", "C152", fetcher=lambda h: None,
        )
        assert result is None and is_type is False
        # A2611-13: a transient Wikipedia error (429/5xx/timeout) is not a
        # confirmed miss — it must not cache "no type photo" for PHOTO_CACHE_DAYS.
        row = self.conn.execute(
            "SELECT thumbnail_url FROM type_photos WHERE type_code='C152'"
        ).fetchone()
        assert row is None

    def test_type_only_mode_skips_specific_paths(self, monkeypatch):
        """resolve_photo(conn, "", type_code) is the type-only mode used by
        api._photos._fetch_type_photo — must not touch the photos table or
        invoke the specific-aircraft fetcher."""
        monkeypatch.setattr(photo_sources, "_WIKIPEDIA_ENABLED", True)
        self.conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, type_desc, flags) "
            "VALUES ('probe01', 'G-PRB', 'C152', 'Cessna 152', 0)"
        )
        self.conn.commit()
        called = []
        monkeypatch.setattr(photo_sources, "_fetch_wikipedia_type",
                            lambda desc: PhotoResult(thumbnail_url="https://w/x.jpg",
                                                     photographer="Wikipedia"))
        result, is_type = photo_sources.resolve_photo(
            self.conn, "", "C152", fetcher=lambda h: called.append(h) or None,
        )
        assert is_type is True
        assert result["photographer"] == "Wikipedia"
        # Step 5 may legitimately invoke the fetcher against the probe ICAO,
        # but step 4 must NOT invoke it with the empty type-only key.
        assert "" not in called
        # No row written to photos with empty icao_hex.
        assert self.conn.execute(
            "SELECT COUNT(*) FROM photos WHERE icao_hex=''"
        ).fetchone()[0] == 0

    # ----- F01: specific-negative must not suppress the type fallback -------

    def test_specific_negative_falls_through_to_type_cache(self):
        """F01 (Audit 18): a fresh *negative* specific row (thumbnail NULL)
        must NOT suppress an available type photo. Pre-fix step 1 early-returned
        ``(None, False)`` on any fresh specific row, so the type photo a cold
        call served got hidden for the whole PHOTO_CACHE_DAYS TTL."""
        now = self._now()
        # Fresh negative specific row (confirmed-miss for this airframe).
        self.conn.execute(
            "INSERT INTO photos VALUES ('abc123', NULL, NULL, NULL, NULL, ?)",
            (now,),
        )
        # …but the type DOES have a cached photo.
        self.conn.execute(
            "INSERT INTO type_photos VALUES "
            "('B738', 'https://ps.com/b738.jpg', NULL, NULL, NULL, ?)",
            (now,),
        )
        self.conn.commit()
        called = []
        result, is_type = photo_sources.resolve_photo(
            self.conn, "abc123", "B738",
            fetcher=lambda h: called.append(h) or None,
        )
        # Type photo is served instead of the specific-negative None.
        assert result is not None
        assert result["thumbnail_url"] == "https://ps.com/b738.jpg"
        assert is_type is True
        # And the known-missing specific icao is NOT re-fetched (step-4 skip).
        assert called == []

    def test_specific_negative_skips_specific_refetch(self):
        """The step-4 specific fetch must be skipped when a fresh specific
        negative already exists — re-fetching a known-missing airframe on every
        call is wasteful. The type ladder still runs (here it also misses, so
        the call returns the same specific-negative (None, False) as before)."""
        now = self._now()
        self.conn.execute(
            "INSERT INTO photos VALUES ('abc123', NULL, NULL, NULL, NULL, ?)",
            (now,),
        )
        self.conn.commit()
        called = []
        result, is_type = photo_sources.resolve_photo(
            self.conn, "abc123", "B738",
            fetcher=lambda h: called.append(h) or None,
        )
        assert result is None and is_type is False
        # The specific icao must not be re-fetched…
        assert "abc123" not in called
        # …and with no aircraft_db row there is no probe, so nothing is fetched.
        assert called == []

    def test_specific_negative_no_type_code_still_returns_none(self):
        """Guard: the negative-specific-with-NO-type-code path is unchanged —
        a confirmed miss with no possible type fallback still returns
        ``(None, False)`` without invoking the fetcher."""
        now = self._now()
        self.conn.execute(
            "INSERT INTO photos VALUES ('abc123', NULL, NULL, NULL, NULL, ?)",
            (now,),
        )
        self.conn.commit()
        called = []
        result, is_type = photo_sources.resolve_photo(
            self.conn, "abc123", None,
            fetcher=lambda h: called.append(h) or None,
        )
        assert result is None and is_type is False
        assert called == []


# ---------------------------------------------------------------------------
# _fetch_photo_with_status — chain status reporting
# ---------------------------------------------------------------------------

class TestFetchPhotoWithStatus:
    def test_all_clean_misses_returns_miss(self, monkeypatch):
        monkeypatch.setattr(photo_sources, "SOURCES", [
            lambda h: None, lambda h: None, lambda h: None,
        ])
        result, status = photo_sources._fetch_photo_with_status("abc")
        assert result is None
        assert status == "miss"

    def test_hit_returns_hit(self, monkeypatch):
        pr = PhotoResult(thumbnail_url="https://x/y.jpg")
        monkeypatch.setattr(photo_sources, "SOURCES", [
            lambda h: None, lambda h: pr, lambda h: None,
        ])
        result, status = photo_sources._fetch_photo_with_status("abc")
        assert result is pr
        assert status == "hit"

    def test_any_exception_returns_error_when_no_hit(self, monkeypatch):
        def boom(h):
            raise OSError("network")
        monkeypatch.setattr(photo_sources, "SOURCES", [
            lambda h: None, boom, lambda h: None,
        ])
        result, status = photo_sources._fetch_photo_with_status("abc")
        assert result is None
        assert status == "error"

    def test_all_raise_returns_error(self, monkeypatch):
        def boom(h):
            raise OSError("network")
        monkeypatch.setattr(photo_sources, "SOURCES", [boom, boom, boom])
        result, status = photo_sources._fetch_photo_with_status("abc")
        assert result is None
        assert status == "error"


# ---------------------------------------------------------------------------
# resolve_photo — transient-error grace
# ---------------------------------------------------------------------------

class TestResolvePhotoErrorGrace:
    @pytest.fixture(autouse=True)
    def setup(self, tmp_path, monkeypatch):
        monkeypatch.setattr(photo_sources, "_WIKIPEDIA_ENABLED", False)
        db_path = str(tmp_path / "test.db")
        conn = database.connect(db_path)
        conn.executescript(database.DDL)
        database._migrate(conn)
        self.conn = conn
        yield
        conn.close()

    def _stale_positive_row(self, icao: str = "abc123") -> None:
        # Seed a known-good photo row that pre-dates the cache cutoff so the
        # step-1 cache check misses, forcing the resolver into the fetch step.
        old = int(time.time()) - 30 * 86400 - 7200
        self.conn.execute(
            "INSERT INTO photos VALUES (?, 'https://ps.com/t.jpg', "
            "'https://ps.com/big.jpg', 'https://ps.com/page', 'shot-by', ?)",
            (icao, old),
        )
        self.conn.commit()

    def test_resolve_photo_honours_patch_of_public_alias(self, monkeypatch):
        """Code-review follow-up: tests can monkeypatch
        photo_sources.fetch_photo_with_status (the public alias) to control
        resolve_photo's behaviour. Before the fix, _call_fetcher called the
        private _fetch_photo_with_status directly, so patches on the public
        name were silently ignored."""
        # Seed an entry in aircraft_db so step 5 has a probe icao.
        # We use icao_hex="" + a type_code so the resolver enters step 5
        # via the probe path (steps 1, 3 skipped for empty icao).
        self.conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, type_desc) "
            "VALUES ('abc999','SP-PROBE','B738','Boeing 737')"
        )
        self.conn.commit()

        calls: list[str] = []
        sentinel = photo_sources.PhotoResult(
            thumbnail_url="https://plnspttrs.net/sentinel.jpg",
            large_url=None, link_url=None, photographer="patched",
        )

        def _patched(icao_hex: str):
            calls.append(icao_hex)
            return (sentinel, "hit")

        monkeypatch.setattr(photo_sources, "fetch_photo_with_status", _patched)

        result, is_type = photo_sources.resolve_photo(
            self.conn, "", "B738", cache_seconds=30 * 86400,
        )
        assert calls, (
            "fetch_photo_with_status (public alias) was patched but never called; "
            "resolve_photo._call_fetcher must route through the alias"
        )
        assert result is not None
        assert result["photographer"] == "patched"
        assert is_type is True

    def test_source_error_preserves_stale_specific_row(self, monkeypatch):
        """Audit 2026-05-25: a transient source outage (every source raises)
        must NOT overwrite a positive cached photo with NULL. The stale row is
        returned so the caller keeps serving the known-good URL."""
        self._stale_positive_row("abc123")
        def boom(h):
            raise OSError("network")
        monkeypatch.setattr(photo_sources, "SOURCES", [boom, boom, boom])
        # No `fetcher=` kwarg → production path → status-aware grace.
        result, is_type = photo_sources.resolve_photo(self.conn, "abc123", "B738")
        assert is_type is False
        assert result is not None
        assert result["thumbnail_url"] == "https://ps.com/t.jpg"
        # The stale row was NOT overwritten with NULL.
        row = self.conn.execute(
            "SELECT thumbnail_url FROM photos WHERE icao_hex='abc123'"
        ).fetchone()
        assert row["thumbnail_url"] == "https://ps.com/t.jpg"

    def test_clean_miss_writes_negative_specific_row(self, monkeypatch):
        """A clean miss (every source returned None without raising) still
        writes the negative cache row — that's how the resolver knows not to
        keep retrying."""
        monkeypatch.setattr(photo_sources, "SOURCES", [
            lambda h: None, lambda h: None, lambda h: None,
        ])
        result, is_type = photo_sources.resolve_photo(self.conn, "abc123", None)
        assert result is None and is_type is False
        row = self.conn.execute(
            "SELECT thumbnail_url, fetched_at FROM photos WHERE icao_hex='abc123'"
        ).fetchone()
        assert row is not None
        assert row["thumbnail_url"] is None

    def test_source_error_does_not_write_negative_specific_row(self, monkeypatch):
        """A source-error result with no stale positive row must not poison
        the cache either — leave it untouched so the next batch can retry."""
        def boom(h):
            raise OSError("network")
        monkeypatch.setattr(photo_sources, "SOURCES", [boom, boom, boom])
        result, _is_type = photo_sources.resolve_photo(self.conn, "abc123", None)
        assert result is None
        assert self.conn.execute(
            "SELECT COUNT(*) FROM photos WHERE icao_hex='abc123'"
        ).fetchone()[0] == 0

    def test_source_error_during_probe_does_not_write_negative_type_row(self, monkeypatch):
        """Same grace for step 5/6: a probe fetch that errors must not poison
        the type-photo cache. A future request can try again."""
        # Aircraft_db row so the probe path runs.
        self.conn.execute(
            "INSERT INTO aircraft_db (icao_hex, registration, type_code, type_desc, flags)"
            " VALUES ('probe01', 'G-PRB', 'C152', 'Cessna 152', 0)"
        )
        self.conn.commit()
        def boom(h):
            raise OSError("network")
        monkeypatch.setattr(photo_sources, "SOURCES", [boom, boom, boom])
        # icao_hex="" type-only mode goes straight to probe.
        result, _is_type = photo_sources.resolve_photo(self.conn, "", "C152")
        assert result is None
        assert self.conn.execute(
            "SELECT COUNT(*) FROM type_photos WHERE type_code='C152'"
        ).fetchone()[0] == 0
