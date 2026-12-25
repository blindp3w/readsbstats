"""Static checks of nginx-readsbstats.conf (A2612-48a, A2612-48b).

No nginx binary needed: the conf is parsed with a tiny brace/quote-aware
tokenizer that yields a tree of ``location`` blocks and their own directives.
"""

from __future__ import annotations

import base64
import hashlib
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CONF = ROOT / "nginx-readsbstats.conf"
INDEX_HTML = ROOT / "frontend" / "index.html"


@dataclass
class Block:
    header: str                                            # e.g. "location = /stats/favicon.svg"
    directives: list[tuple[str, str]] = field(default_factory=list)   # (name, args) of THIS block only
    children: list["Block"] = field(default_factory=list)

    def add_headers(self) -> dict[str, str]:
        """add_header name (lowercased) -> unquoted value of the first one."""
        out: dict[str, str] = {}
        for name, args in self.directives:
            if name != "add_header":
                continue
            m = re.match(r'\s*(\S+)\s+"([^"]*)"', args)
            assert m, f"unparsable add_header: {args!r}"
            out.setdefault(m.group(1).lower(), m.group(2))
        return out


def _strip_comments(text: str) -> str:
    # Whole-line comments only (the conf has no trailing comments, and '#'
    # may legitimately occur inside quoted values).
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))


def _parse(text: str) -> list[Block]:
    """Parse into top-level blocks; directives outside any block are ignored."""
    text = _strip_comments(text)
    root = Block("root")
    stack = [root]
    buf: list[str] = []
    quote: str | None = None
    for ch in text:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in "\"'":
            quote = ch
            buf.append(ch)
        elif ch == "{":
            blk = Block(" ".join("".join(buf).split()))
            stack[-1].children.append(blk)
            stack.append(blk)
            buf = []
        elif ch == "}":
            stack.pop()
            buf = []
        elif ch == ";":
            stmt = "".join(buf).strip()
            buf = []
            if stmt:
                name, _, args = stmt.partition(" ")
                stack[-1].directives.append((name, args.strip()))
        else:
            buf.append(ch)
    assert quote is None and len(stack) == 1, "unbalanced quotes/braces in conf"
    return root.children


def _walk(blocks: list[Block]):
    for b in blocks:
        yield b
        yield from _walk(b.children)


def _locations() -> dict[str, Block]:
    locs = {}
    for b in _walk(_parse(CONF.read_text())):
        if b.header.startswith("location"):
            locs[b.header] = b
    return locs


# ---------------------------------------------------------------------------
# Parser self-checks (so a parser regression can't make the policy tests vacuous)
# ---------------------------------------------------------------------------

def test_parser_finds_expected_locations():
    assert set(_locations()) == {
        "location /stats/",
        "location /stats/api/",
        "location /stats/assets/",
        "location = /stats/favicon.svg",
    }


def test_parser_separates_parent_and_child_directives():
    locs = _locations()
    # Child add_headers must not leak into the parent block, nor vice versa.
    assert locs["location /stats/"].add_headers()["cross-origin-opener-policy"] == "same-origin"
    assert "cache-control" not in locs["location /stats/"].add_headers()
    assert "cache-control" in locs["location /stats/assets/"].add_headers()


# ---------------------------------------------------------------------------
# A2612-48a: CSP script hash == inline theme bootstrap in frontend/index.html
# ---------------------------------------------------------------------------

class _InlineScripts(HTMLParser):
    """Collect the exact text of every <script> without a src attribute
    (an HTML parser, not a regex: any case, attributes, whitespace)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.bodies: list[str] = []
        self._cur: list[str] | None = None

    def handle_starttag(self, tag, attrs):
        if tag == "script" and not any(k == "src" for k, _ in attrs):
            self._cur = []

    def handle_data(self, data):
        if self._cur is not None:
            self._cur.append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self._cur is not None:
            self.bodies.append("".join(self._cur))
            self._cur = None


def _inline_script_hash() -> str:
    parser = _InlineScripts()
    parser.feed(INDEX_HTML.read_text())
    parser.close()
    assert len(parser.bodies) == 1, (
        f"expected exactly one inline <script> in frontend/index.html, found {len(parser.bodies)}")
    digest = hashlib.sha256(parser.bodies[0].encode("utf-8")).digest()
    return base64.b64encode(digest).decode()


def test_stats_csp_contains_hash_of_inline_theme_script():
    csp = _locations()["location /stats/"].add_headers()["content-security-policy"]
    script_src = re.search(r"script-src([^;]*)", csp)
    assert script_src, "CSP has no script-src"
    assert f"'sha256-{_inline_script_hash()}'" in script_src.group(1), (
        "frontend/index.html inline <script> changed: recompute the sha256 in the "
        "location /stats/ CSP (see the comment above it in nginx-readsbstats.conf)"
    )


def test_api_location_csp_is_default_none_without_script_hash():
    # The hash belongs only to the SPA shell; the API block stays maximally strict.
    csp = _locations()["location /stats/api/"].add_headers()["content-security-policy"]
    assert csp == "default-src 'none'"


# ---------------------------------------------------------------------------
# A2612-48b: add_header inheritance trap (A13-052) — every location restates
# the baseline security headers; CSP required on the three non-asset blocks.
# ---------------------------------------------------------------------------

BASELINE = {"x-frame-options", "x-content-type-options", "referrer-policy"}
NEEDS_CSP = {"location /stats/", "location /stats/api/", "location = /stats/favicon.svg"}


@pytest.mark.parametrize("header", sorted(_locations()))
def test_location_sets_baseline_security_headers(header):
    got = set(_locations()[header].add_headers())
    missing = BASELINE - got
    assert not missing, f"{header} is missing add_header {sorted(missing)}"


@pytest.mark.parametrize("header", sorted(NEEDS_CSP))
def test_location_sets_content_security_policy(header):
    assert "content-security-policy" in _locations()[header].add_headers(), (
        f"{header} has no Content-Security-Policy"
    )


# ---------------------------------------------------------------------------
# A2612-25: nginx compresses the static files it serves itself (HTML and JSON
# come compressed from the web service).
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("header", ["location /stats/assets/", "location = /stats/favicon.svg"])
def test_static_files_are_compressed(header):
    directives = dict(_locations()[header].directives)
    assert directives.get("gzip") == "on"
    # Caches must keep the compressed and the plain copy apart.
    assert directives.get("gzip_vary") == "on"
    assert int(directives["gzip_min_length"]) <= 1024


def test_compressed_types_cover_the_spa_files():
    # .js is application/javascript in nginx's older mime.types and
    # text/javascript in newer ones; both must match.
    assets = dict(_locations()["location /stats/assets/"].directives)["gzip_types"].split()
    assert {"application/javascript", "text/javascript", "text/css", "image/svg+xml"} <= set(assets)
    icon = dict(_locations()["location = /stats/favicon.svg"].directives)["gzip_types"].split()
    assert "image/svg+xml" in icon
    # nginx warns about a duplicate: text/html is always compressed.
    assert "text/html" not in assets + icon
