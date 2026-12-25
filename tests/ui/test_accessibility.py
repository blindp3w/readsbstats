"""Playwright: axe-core (WCAG 2.x A and AA) on every page, phone and desktop width.

axe-core comes from frontend/node_modules (npm dev dependency, version pinned
there), so `npm ci` has to have run, as for the build itself.
"""
from pathlib import Path

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.ui

AXE = Path(__file__).resolve().parents[2] / "frontend/node_modules/axe-core/axe.min.js"

WIDTHS = {"desktop": 1280, "phone": 412}

# Path and an element that is there only once the page has its data.
PAGES = {
    "stats":     ("/", '[data-testid="flag-pill-military"]'),
    "history":   ("/history", '[data-testid="history-results"] a[href*="/flight/"]'),
    "map":       ("/map", '[data-testid="map-container"] canvas'),
    "gallery":   ("/gallery", '[data-testid="gallery-grid"], [data-testid="gallery-empty"]'),
    "aircraft":  ("/aircraft/aabbcc", '[data-testid="aircraft-info-card"]'),
    "flight":    ("/flight/{flight_id}", '[data-testid="route-marker-start"]'),
    "metrics":   ("/metrics", '[data-testid="metrics-no-data"]'),
    "feeders":   ("/feeders", '[data-testid="feeders-not-configured"], '
                              '[data-testid="feeders-all-unavailable"], '
                              '[data-testid="feeders-table"]'),
    "watchlist": ("/watchlist", '[data-testid="watchlist-empty"]'),
    "settings":  ("/settings", '[data-testid="settings-row"]'),
    "vdl2":      ("/vdl2", '[data-testid="vdl2-message-row"]'),
}

RUN_AXE = """axe.run(document, {
  runOnly: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa'],
  resultTypes: ['violations'],
}).then((r) => ({
  checked: r.passes.length,
  problems: r.violations.flatMap((v) =>
    v.nodes.map((n) => `${v.id}: ${n.target.join(' ')} | ${n.failureSummary}`)),
}))"""


def _scan(page) -> list[str]:
    page.evaluate(AXE.read_text(encoding="utf-8"))
    result = page.evaluate(RUN_AXE)
    assert result["checked"] > 10, "axe checked almost nothing: was the page empty?"
    return result["problems"]


@pytest.fixture(params=WIDTHS)
def axe_page(request, _chromium_browser):
    # Reduced motion, so that no element is measured in the middle of a fade.
    ctx = _chromium_browser.new_context(
        viewport={"width": WIDTHS[request.param], "height": 900}, reduced_motion="reduce")
    yield ctx.new_page()
    ctx.close()


@pytest.mark.parametrize("name", PAGES)
def test_page_has_no_accessibility_violations(vdl2_server, axe_page, name):
    base_url, flight_id = vdl2_server
    path, ready = PAGES[name]
    axe_page.goto(base_url + path.format(flight_id=flight_id), wait_until="load")
    expect(axe_page.locator(ready).first).to_be_visible()
    expect(axe_page.locator(".animate-pulse")).to_have_count(0)
    problems = _scan(axe_page)
    assert not problems, "\n".join(problems)


def test_the_scan_finds_a_planted_violation(vdl2_server, axe_page):
    axe_page.goto(f"{vdl2_server[0]}/settings", wait_until="load")
    expect(axe_page.locator(PAGES["settings"][1]).first).to_be_visible()
    axe_page.evaluate("document.querySelector('main').append(document.createElement('button'))")
    assert any(p.startswith("button-name:") for p in _scan(axe_page))
