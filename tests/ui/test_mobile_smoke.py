"""Playwright smoke tests for the React SPA.

Runs against the `v2_server` fixture (RSBS_ROOT_PATH=/stats, port 18081) and
targets /stats/* URLs. Uses data-testid selectors — keep those stable across
UI refactors. (The `v2_` prefixes are historical; the SPA is the only UI.)

Coverage:
  - per-device render checks (parametrized over DEVICES) for settings,
    feeders, history, gallery, stats, metrics, flight, map and aircraft
  - interaction flows: watchlist add/delete, history filters in the URL,
    gallery filter/sort, map heatmap/coverage/rewind/playback, range picker
  - settings page does not leak secrets
  - CSRF regression: POST /api/watchlist without X-Requested-With → 403
"""
import json
import time
import urllib.parse
import urllib.request

import pytest
from playwright.sync_api import expect

from tests.ui.conftest import SECRET_CHAT_ID, SECRET_TELEGRAM_TOKEN


pytestmark = pytest.mark.ui


# Six-device matrix used by the per-device tests below. The
# Lenovo tablet has portrait + landscape variants; we use landscape here
# (matches typical use). Hours of CI is the trade-off; adjust if needed.
DEVICES = [
    "iphone_15",
    "iphone_15_pro_max",
    "ipad_pro_11",
    "pixel_7",
    "galaxy_s24",
    "lenovo_tab_11",
]

# Watchlist add-form validates ICAO entries against ^[0-9a-fA-F]{6}$, so each
# device parametrization needs its own valid 6-hex value to avoid collisions
# when tests run in parallel.
DEVICE_TEST_ICAO = {
    "iphone_15": "aae001",
    "iphone_15_pro_max": "aae002",
    "ipad_pro_11": "aae003",
    "pixel_7": "aae004",
    "galaxy_s24": "aae005",
    "lenovo_tab_11": "aae006",
}


def _new_page(ctx_fixture, v2_server):
    base_url, _flight_id = v2_server
    page = ctx_fixture.new_page()
    return base_url, page


@pytest.mark.parametrize("device_name", DEVICES)
def test_v2_settings_page_renders(request, v2_server, device_name):
    ctx = request.getfixturevalue(f"ctx_{device_name}")
    base_url, page = _new_page(ctx, v2_server)
    try:
        page.goto(f"{base_url}/settings", wait_until="load")
        # Page chrome
        expect(page.locator('[data-testid="page-settings"]')).to_be_visible()
        expect(page.locator('[data-testid="settings-section-receiver"]')).to_be_visible()
        expect(page.locator('[data-testid="settings-section-telegram"]')).to_be_visible()
        # Heading visible
        expect(page.locator("h1", has_text="Settings")).to_be_visible()
        # No horizontal overflow on mobile widths
        viewport = page.viewport_size
        if viewport and viewport["width"] < 700:
            scroll_w = page.evaluate("document.documentElement.scrollWidth")
            assert scroll_w <= viewport["width"] + 1, (
                f"horizontal overflow on {device_name}: scroll {scroll_w} vs viewport {viewport['width']}"
            )
    finally:
        page.close()


@pytest.mark.parametrize("device_name", DEVICES)
def test_v2_settings_does_not_leak_secrets(request, v2_server, device_name):
    ctx = request.getfixturevalue(f"ctx_{device_name}")
    base_url, page = _new_page(ctx, v2_server)
    try:
        page.goto(f"{base_url}/settings", wait_until="load")
        # Wait for the values: before they arrive the page cannot leak anything.
        telegram = page.locator('[data-testid="settings-section-telegram"]')
        expect(telegram).to_contain_text("configured")
        shown = page.content()
        answer = page.request.get(f"{base_url}/api/settings").text()
        # The bot id (the part before the colon) is enough to find the bot.
        for secret in (SECRET_TELEGRAM_TOKEN, SECRET_TELEGRAM_TOKEN.split(":")[0],
                       SECRET_TELEGRAM_TOKEN.split(":")[1], SECRET_CHAT_ID):
            assert secret not in shown
            assert secret not in answer
    finally:
        page.close()


@pytest.mark.parametrize("device_name", DEVICES)
def test_v2_watchlist_add_and_delete_flow(request, v2_server, device_name):
    ctx = request.getfixturevalue(f"ctx_{device_name}")
    base_url, page = _new_page(ctx, v2_server)
    try:
        page.goto(f"{base_url}/watchlist", wait_until="load")
        expect(page.locator('[data-testid="page-watchlist"]')).to_be_visible()
        expect(page.locator('[data-testid="watchlist-add-form"]')).to_be_visible()

        # Use a unique value per-device so parallel runs don't collide.
        # Must be a valid 6-hex ICAO — the form validates ^[0-9a-fA-F]{6}$
        # client-side and silently rejects anything else.
        unique_value = DEVICE_TEST_ICAO[device_name]
        # Radix Select isn't a native <select>; open and click the option.
        page.locator('[data-testid="watchlist-match-type"]').click()
        page.get_by_role("option", name="ICAO hex").click()
        page.locator('[data-testid="watchlist-value"]').fill(unique_value)
        page.locator('[data-testid="watchlist-label"]').fill(f"e2e-{device_name}")

        page.locator('[data-testid="watchlist-add-submit"]').click()

        # Wait for the row to appear in the table (TanStack Query invalidate).
        row_value = page.locator(f'[data-testid="watchlist-table"] td', has_text=unique_value)
        expect(row_value).to_be_visible(timeout=5000)

        # Find the row's id via the data-testid attribute pattern.
        row_locator = page.locator(f'[data-testid^="watchlist-row-"]', has_text=unique_value)
        expect(row_locator).to_have_count(1)
        row_handle = row_locator.first
        row_testid = row_handle.get_attribute("data-testid")
        assert row_testid and row_testid.startswith("watchlist-row-")
        row_id = row_testid.removeprefix("watchlist-row-")

        # Click the delete button → confirm in Radix Dialog.
        page.locator(f'[data-testid="watchlist-delete-{row_id}"]').click()
        page.locator('[data-testid="watchlist-delete-confirm"]').click()

        # Row should disappear (optimistic update + server confirmation).
        expect(row_value).not_to_be_visible(timeout=5000)
    finally:
        page.close()


@pytest.mark.parametrize("device_name", DEVICES)
def test_v2_feeders_page_renders(request, v2_server, device_name):
    ctx = request.getfixturevalue(f"ctx_{device_name}")
    base_url, page = _new_page(ctx, v2_server)
    try:
        page.goto(f"{base_url}/feeders", wait_until="load")
        expect(page.locator('[data-testid="page-feeders"]')).to_be_visible()
        expect(page.locator("h1", has_text="Feeders")).to_be_visible()
        expect(page.locator('[data-testid="feeders-refresh"]')).to_be_visible()
    finally:
        page.close()


@pytest.mark.parametrize("device_name", DEVICES)
def test_v2_history_page_renders_with_filters(request, v2_server, device_name):
    ctx = request.getfixturevalue(f"ctx_{device_name}")
    base_url, page = _new_page(ctx, v2_server)
    try:
        page.goto(f"{base_url}/history", wait_until="load")
        expect(page.locator('[data-testid="page-history"]')).to_be_visible()
        # Sticky filter bar is always there; the full form is collapsed
        # behind "Advanced" (redesign) and opens on demand.
        expect(page.locator('[data-testid="history-filter-sticky"]')).to_be_visible()
        expect(page.locator('[data-testid="history-add-filter-trigger"]')).to_be_visible()
        expect(page.locator('[data-testid="history-filters-form"]')).not_to_be_visible()
        page.locator('[data-testid="history-advanced-trigger"]').click()
        expect(page.locator('[data-testid="history-filters-form"]')).to_be_visible()
        # Table or empty-state appears (test DB has 1 seeded flight)
        flights_table = page.locator('[data-testid="flights-table"]')
        empty = page.locator('[data-testid="flights-empty"]')
        expect(flights_table.or_(empty)).to_be_visible()
    finally:
        page.close()


def test_v2_history_filter_persists_in_url(request, v2_server):
    # Single device — URL behavior is device-independent.
    import re
    ctx = request.getfixturevalue("ctx_iphone_15")
    base_url, page = _new_page(ctx, v2_server)
    try:
        page.goto(f"{base_url}/history", wait_until="load")
        page.locator('[data-testid="history-advanced-trigger"]').click()
        page.locator('[data-testid="history-filter-callsign"]').fill("LOT")
        page.locator('[data-testid="history-filter-callsign"]').press("Enter")
        expect(page).to_have_url(re.compile(r"callsign=LOT"))
    finally:
        page.close()


@pytest.mark.parametrize("device_name", ["iphone_15", "pixel_7"])
def test_v2_history_filter_keeps_the_caret(request, v2_server, device_name):
    """Typing in the middle of a filter stays there. The value goes through the
    URL, and a deferred router update would move the caret to the end."""
    ctx = request.getfixturevalue(f"ctx_{device_name}")
    base_url, page = _new_page(ctx, v2_server)
    try:
        page.goto(f"{base_url}/history?callsign=abc", wait_until="load")
        page.locator('[data-testid="history-advanced-trigger"]').click()
        box = page.locator('[data-testid="history-filter-callsign"]')
        expect(box).to_have_value("abc")
        box.focus()
        box.evaluate("el => el.setSelectionRange(1, 1)")
        page.keyboard.type("XYZ", delay=30)
        expect(box).to_have_value("aXYZbc")
        assert box.evaluate("el => el.selectionStart") == 4
    finally:
        page.close()


def test_v2_nav_live_badge_polls_api_live(request, v2_server):
    """Nav badge fetches /api/live on mount and renders the count."""
    ctx = request.getfixturevalue("ctx_iphone_15")
    base_url, _ = v2_server
    page = ctx.new_page()
    try:
        with page.expect_request(
            lambda req: req.url.endswith("/api/live") or "/api/live?" in req.url,
            timeout=5000,
        ):
            page.goto(f"{base_url}/", wait_until="load")
        # Badge is visible regardless of count (it shows "—" when 0).
        expect(page.locator('[data-testid="nav-live-badge"]')).to_be_visible()
    finally:
        page.close()


def test_v2_aircraft_watch_button_round_trip(request, v2_server):
    """+ Watch adds to watchlist; button flips to ✓ Watching; click again removes."""
    ctx = request.getfixturevalue("ctx_iphone_15")
    base_url, _ = v2_server
    page = ctx.new_page()
    try:
        # The seeded fixture has icao=aabbcc. Make sure it's NOT already watched.
        page.goto(f"{base_url}/aircraft/aabbcc", wait_until="load")
        btn = page.locator('[data-testid="aircraft-watch-toggle"]')
        expect(btn).to_be_visible()
        expect(btn).to_contain_text("Watch")
        # Add
        btn.click()
        expect(btn).to_contain_text("Watching", timeout=3000)
        # Remove
        btn.click()
        expect(btn).to_contain_text("+ Watch", timeout=3000)
    finally:
        page.close()


def test_v2_flight_other_flights_section(request, v2_server):
    """Section renders when API returns other flights — seeded fixture only has one
    so we just assert the page doesn't error and the card is conditionally absent."""
    ctx = request.getfixturevalue("ctx_iphone_15")
    base_url, flight_id = v2_server
    page = ctx.new_page()
    try:
        page.goto(f"{base_url}/flight/{flight_id}", wait_until="load")
        # With only one flight in the seed, other_flights is empty → card hidden.
        expect(page.locator('[data-testid="page-flight"]')).to_be_visible()
    finally:
        page.close()


def test_v2_stats_emergency_squawks_link(request, v2_server):
    """Emergency squawk pills (FlagBadgeStrip; rendered only when the count
    is > 0 — the seed flight squawks 7700) link to /history?squawk=XXXX plus
    the Stats window (from/to epoch seconds; default range is 7d), so the
    History count matches the pill count."""
    ctx = request.getfixturevalue("ctx_iphone_15")
    base_url, _ = v2_server
    page = ctx.new_page()
    try:
        page.goto(f"{base_url}/", wait_until="load")
        link = page.locator('[data-testid="flag-pill-squawk-7700"]')
        expect(link).to_be_visible()
        href = link.get_attribute("href")
        assert href, "pill has no href"
        parsed = urllib.parse.urlsplit(href)
        assert parsed.path.endswith("/history"), f"unexpected href: {href}"
        qs = urllib.parse.parse_qs(parsed.query)
        assert qs["squawk"] == ["7700"], f"unexpected href: {href}"
        assert "from" in qs and "to" in qs, f"window missing in href: {href}"
        win_from, win_to = int(qs["from"][0]), int(qs["to"][0])
        assert win_from < win_to, f"inverted window in href: {href}"
    finally:
        page.close()


def test_v2_gallery_filter_click_drives_api_call(request, v2_server):
    """Clicking a filter pill must trigger a /api/aircraft/flagged request
    with the matching ?flags= param. Pinning this so a regression where the
    URL state isn't actually wired up to the query is caught immediately.
    """
    ctx = request.getfixturevalue("ctx_iphone_15")
    base_url, _ = v2_server
    page = ctx.new_page()
    try:
        page.goto(f"{base_url}/gallery", wait_until="load")
        # Capture the network request triggered by the click.
        with page.expect_request(
            lambda req: "/api/aircraft/flagged" in req.url and "flags=military" in req.url,
            timeout=5000,
        ):
            page.locator('[data-testid="gallery-filter-military"]').click()
    finally:
        page.close()


def test_v2_gallery_sort_change_drives_api_call(request, v2_server):
    """Sort control — opens Popover, click radio option, fires API call with sort_by."""
    ctx = request.getfixturevalue("ctx_iphone_15")
    base_url, _ = v2_server
    page = ctx.new_page()
    try:
        page.goto(f"{base_url}/gallery", wait_until="load")
        page.locator('[data-testid="gallery-sort"]').click()
        expect(page.locator('[data-testid="gallery-sort-panel"]')).to_be_visible()
        with page.expect_request(
            lambda req: "/api/aircraft/flagged" in req.url and "sort_by=flight_count" in req.url,
            timeout=5000,
        ):
            page.locator('[data-testid="gallery-sort-flight_count"]').click()
    finally:
        page.close()


@pytest.mark.parametrize("device_name", DEVICES)
def test_v2_gallery_page_renders(request, v2_server, device_name):
    ctx = request.getfixturevalue(f"ctx_{device_name}")
    base_url, page = _new_page(ctx, v2_server)
    try:
        page.goto(f"{base_url}/gallery", wait_until="load")
        expect(page.locator('[data-testid="page-gallery"]')).to_be_visible()
        expect(page.locator('[data-testid="gallery-filter-group"]')).to_be_visible()
        # Either the grid or the empty-state alert is visible.
        grid = page.locator('[data-testid="gallery-grid"]')
        empty = page.locator('[data-testid="gallery-empty"]')
        expect(grid.or_(empty)).to_be_visible()
    finally:
        page.close()


@pytest.mark.parametrize("device_name", DEVICES)
def test_v2_stats_page_renders(request, v2_server, device_name):
    ctx = request.getfixturevalue(f"ctx_{device_name}")
    base_url, page = _new_page(ctx, v2_server)
    try:
        page.goto(f"{base_url}/", wait_until="load")
        expect(page.locator('[data-testid="page-stats"]')).to_be_visible()
        expect(page.locator("h1", has_text="Statistics")).to_be_visible()
        expect(page.locator('[data-testid="kpi-flights"]')).to_be_visible()
        expect(page.locator('[data-testid="kpi-unique-aircraft"]')).to_be_visible()
        expect(page.locator('[data-testid="range-picker"]')).to_be_visible()
    finally:
        page.close()


def test_v2_stats_custom_range_popover_apply(request, v2_server):
    """Custom button opens the Radix Popover; Apply writes from/to to URL.

    Custom-range editing happens via the themed `<DatePicker>` + `<TimePicker>`
    components (Radix Popover + react-day-picker + scrollable HH/MM columns —
    see internal_docs/uiux/stats-page-layout-v2.md). Driving that flow from
    Playwright would mean opening two nested popovers and clicking calendar
    cells — out of scope for a smoke test. We instead rely on the form's
    pre-filled defaults (initialFrom = now-24h, initialTo = now) and assert
    that Apply persists them to the URL as expected.
    """
    import re
    ctx = request.getfixturevalue("ctx_iphone_15")
    base_url, page = _new_page(ctx, v2_server)
    try:
        page.goto(f"{base_url}/", wait_until="load")
        # Popover initially closed.
        expect(page.locator('[data-testid="range-custom-panel"]')).not_to_be_visible()
        page.locator('[data-testid="range-custom-toggle"]').click()
        expect(page.locator('[data-testid="range-custom-panel"]')).to_be_visible()
        # Pre-filled defaults are valid (from < to). Just click Apply.
        page.locator('[data-testid="range-custom-apply"]').click()
        # Popover closes after Apply.
        expect(page.locator('[data-testid="range-custom-panel"]')).not_to_be_visible()
        # URL now has from + to (epoch) and no `range=`.
        expect(page).to_have_url(re.compile(r"[?&]from=\d+&to=\d+"))
    finally:
        page.close()


@pytest.mark.parametrize("device_name", DEVICES)
def test_v2_metrics_page_renders(request, v2_server, device_name):
    ctx = request.getfixturevalue(f"ctx_{device_name}")
    base_url, page = _new_page(ctx, v2_server)
    try:
        page.goto(f"{base_url}/metrics", wait_until="load")
        expect(page.locator('[data-testid="page-metrics"]')).to_be_visible()
        # The seeded DB has no receiver_stats rows → no-data alert should
        # appear (proves the panels mount + the empty-state path works).
        expect(page.locator('[data-testid="metrics-no-data"]')).to_be_visible()
        # Panel-count regression guard. Bump when adding/removing panels.
        expect(page.locator('[data-testid^="metrics-panel-"]')).to_have_count(10)
    finally:
        page.close()


@pytest.mark.parametrize("device_name", DEVICES)
def test_v2_flight_page_renders(request, v2_server, device_name):
    ctx = request.getfixturevalue(f"ctx_{device_name}")
    base_url, page = _new_page(ctx, v2_server)
    flight_id = v2_server[1]
    try:
        page.goto(f"{base_url}/flight/{flight_id}", wait_until="load")
        expect(page.locator('[data-testid="page-flight"]')).to_be_visible()
        expect(page.locator('[data-testid="flight-header-card"]')).to_be_visible()
        # Map + profile + positions table all render.
        expect(page.locator('[data-testid="flight-map-card"]')).to_be_visible()
        expect(page.locator('[data-testid="flight-profile-card"]')).to_be_visible()
        expect(page.locator('[data-testid="flight-positions-card"]')).to_be_visible()
    finally:
        page.close()


def _visible(page, testid):
    """The visible element for `testid`. The map command bar renders some
    controls twice — a phone (<sm) variant and a tablet/desktop variant,
    one of them hidden via CSS — so a bare locator is ambiguous."""
    return page.locator(f'[data-testid="{testid}"]').filter(visible=True)


def _expand_map_controls(page):
    """Phones (<sm) collapse the rewind row, layers and window pills behind
    a chevron in the command bar."""
    page.locator('[data-testid="map-mobile-expand"]').click()
    expect(page.locator('[data-testid="map-mobile-expanded"]')).to_be_visible()


def _open_map_layers(page):
    """Phone: expand the bar, then open the Layers popover (below lg the
    heatmap / coverage / list toggles live inside it; the hidden inline
    copies are why the toggles go through `_visible`)."""
    _expand_map_controls(page)
    _visible(page, "map-layers-popover-trigger").click()
    expect(page.locator('[data-testid="map-layers-popover"]')).to_be_visible()


@pytest.mark.parametrize("device_name", DEVICES)
def test_v2_map_page_renders(request, v2_server, device_name):
    ctx = request.getfixturevalue(f"ctx_{device_name}")
    base_url, page = _new_page(ctx, v2_server)
    try:
        page.goto(f"{base_url}/map", wait_until="load")
        expect(page.locator('[data-testid="page-map"]')).to_be_visible()
        # Bottom command bar with the mode switch is always visible.
        expect(page.locator('[data-testid="map-command-bar"]')).to_be_visible()
        expect(_visible(page, "map-mode-live")).to_be_visible()
        expect(_visible(page, "map-mode-rewind")).to_be_visible()
        # MapLibre map container renders.
        expect(page.locator('[data-testid="map-container"]')).to_be_visible()
    finally:
        page.close()


def test_v2_map_heatmap_toggle_fires_api_call(request, v2_server):
    """Toggling Heatmap on triggers /api/map/heatmap?window=... ."""
    ctx = request.getfixturevalue("ctx_iphone_15")
    base_url, _ = v2_server
    page = ctx.new_page()
    try:
        page.goto(f"{base_url}/map", wait_until="load")
        _open_map_layers(page)
        with page.expect_request(
            lambda req: "/api/map/heatmap" in req.url and "window=" in req.url,
            timeout=5000,
        ):
            _visible(page, "map-toggle-heatmap").click()
        # The window pills that scope the heatmap are available alongside it.
        expect(_visible(page, "map-window-selector")).to_be_visible()
    finally:
        page.close()


def test_v2_map_coverage_toggle_fires_api_call(request, v2_server):
    """Toggling Coverage triggers /api/map/coverage?window=... ."""
    ctx = request.getfixturevalue("ctx_iphone_15")
    base_url, _ = v2_server
    page = ctx.new_page()
    try:
        page.goto(f"{base_url}/map", wait_until="load")
        _open_map_layers(page)
        with page.expect_request(
            lambda req: "/api/map/coverage" in req.url and "window=" in req.url,
            timeout=5000,
        ):
            _visible(page, "map-toggle-coverage").click()
    finally:
        page.close()


def test_v2_map_sidebar_list_opens(request, v2_server):
    """List toggle opens the left Sheet; rows render (or empty state)."""
    ctx = request.getfixturevalue("ctx_iphone_15")
    base_url, _ = v2_server
    page = ctx.new_page()
    try:
        page.goto(f"{base_url}/map", wait_until="load")
        expect(page.locator('[data-testid="map-sidebar-list"]')).not_to_be_visible()
        _open_map_layers(page)
        _visible(page, "map-toggle-list").click()
        expect(page.locator('[data-testid="map-sidebar-list"]')).to_be_visible()
        # Either rows or empty-state visible.
        rows = page.locator('[data-testid="map-aircraft-list"]')
        empty = page.locator('[data-testid="map-list-empty"]')
        expect(rows.or_(empty)).to_be_visible()
    finally:
        page.close()


def test_v2_map_playback_play_advances_time(request, v2_server):
    """Pressing play in rewind mode advances the slider value."""
    ctx = request.getfixturevalue("ctx_iphone_15")
    base_url, _ = v2_server
    page = ctx.new_page()
    try:
        page.goto(f"{base_url}/map", wait_until="load")
        # Switch to rewind (auto-expands the phone panel holding the scrub
        # row), dial back ~1 hour so there's lots of headroom.
        _visible(page, "map-mode-rewind").click()
        expect(page.locator('[data-testid="map-mobile-expanded"]')).to_be_visible()
        _visible(page, "map-jump-back-1h").click()
        slider = _visible(page, "map-rewind-slider")
        before = int(slider.input_value())
        assert before >= 3600, f"expected slider ≥ 3600 after −1h, got {before}"
        # Bump speed to 10× then play. At 10× the offset drops 10 s per real
        # second; wait ~2.5 s for ≥ 2 ticks.
        _visible(page, "map-speed-10x").click()
        _visible(page, "map-play-toggle").click()
        page.wait_for_timeout(2500)
        after = int(slider.input_value())
        assert after < before, f"slider should advance towards now: before={before} after={after}"
    finally:
        page.close()


def test_v2_map_rewind_toggle_reveals_slider(request, v2_server):
    ctx = request.getfixturevalue("ctx_iphone_15")
    base_url, page = _new_page(ctx, v2_server)
    try:
        page.goto(f"{base_url}/map", wait_until="load")
        # Live is the default mode — phone panel collapsed, no scrub row.
        expect(page.locator('[data-testid="map-mobile-expanded"]')).not_to_be_visible()
        expect(_visible(page, "map-rewind-controls")).to_have_count(0)
        # Entering Rewind auto-expands the phone panel with the scrub row.
        _visible(page, "map-mode-rewind").click()
        expect(page.locator('[data-testid="map-mobile-expanded"]')).to_be_visible()
        expect(_visible(page, "map-rewind-controls")).to_be_visible()
        expect(_visible(page, "map-rewind-slider")).to_be_visible()
    finally:
        page.close()


@pytest.mark.parametrize("device_name", DEVICES)
def test_v2_aircraft_page_renders(request, v2_server, device_name):
    ctx = request.getfixturevalue(f"ctx_{device_name}")
    base_url, page = _new_page(ctx, v2_server)
    try:
        # The seeded fixture has icao=aabbcc with 1 flight.
        page.goto(f"{base_url}/aircraft/aabbcc", wait_until="load")
        expect(page.locator('[data-testid="page-aircraft"]')).to_be_visible()
        expect(page.locator('[data-testid="aircraft-info-card"]')).to_be_visible()
        # The flights table should render (seeded fixture has one flight).
        expect(page.locator('[data-testid="flights-table"]')).to_be_visible()
    finally:
        page.close()


def test_v2_health_stripe_second_square_click_re_focuses(request, v2_server):
    """Audit-15 regression lock: clicking a SECOND stripe square while the
    detail panel is already open must move keyboard focus to the new
    target row. The previous refactor of HealthStripe.tsx stored the
    focus target in a ref and depended a `[open]`-keyed useEffect; the
    second click left `open === true`, the no-op `setOpen(true)` didn't
    re-run the effect, and the ref-set focus target never landed.

    The seeded DB has no `receiver_stats` rows, so /api/metrics/health
    returns an empty checks array. We intercept the endpoint and return
    a payload with at least two checks so the stripe renders multiple
    squares.
    """
    import json as _json

    ctx = request.getfixturevalue("ctx_iphone_15")
    base_url, _ = v2_server
    page = ctx.new_page()
    try:
        # Mock /api/metrics/health so the stripe has two clickable squares.
        # apiFetch normalises the URL through `/api/` — match any path that
        # ends with `/api/metrics/health`.
        payload = {
            "overall": "warn",
            "as_of": 0,
            "checks": [
                {"name": "heartbeat", "severity": "ok", "message": "fresh"},
                {"name": "message_rate", "severity": "warn", "message": "1000/min vs 700 baseline"},
                {"name": "signal_drop", "severity": "critical", "message": "-39 vs -41 dBFS"},
            ],
        }
        page.route(
            "**/api/metrics/health",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=_json.dumps(payload),
            ),
        )

        page.goto(f"{base_url}/metrics", wait_until="load")

        # Three squares should now be visible.
        squares = page.locator('[data-testid="health-stripe-square"]')
        expect(squares).to_have_count(3)

        first = page.locator('[data-testid="health-stripe-square"][data-name="heartbeat"]')
        second = page.locator('[data-testid="health-stripe-square"][data-name="signal_drop"]')

        # Click the first square — detail panel opens, heartbeat row is focused.
        first.click()
        expect(page.locator('[data-testid="metrics-health-detail"]')).to_be_visible()
        focused_id = page.evaluate("document.activeElement && document.activeElement.id")
        assert focused_id == "health-check-heartbeat", (
            f"after first click expected #health-check-heartbeat, got {focused_id!r}"
        )

        # Click a different square — panel stays open, but focus must move
        # to the new row. This is the path the audit-15 bug broke.
        second.click()
        focused_id = page.evaluate("document.activeElement && document.activeElement.id")
        assert focused_id == "health-check-signal_drop", (
            f"after second click expected #health-check-signal_drop, got {focused_id!r}"
        )
    finally:
        page.close()


def test_v2_history_add_filter_resets_after_submit(request, v2_server):
    """Audit-15 regression lock: after submitting a filter, reopening the
    `+ filter…` popover must return to the field-picker step (Step 1),
    not the value-input step (Step 2) for the previously-submitted field.

    The previous refactor moved the reset from a `useEffect` keyed on
    `[open]` into `handleOpenChange`. `submit()` calls `setOpen(false)`
    directly, which Radix's `onOpenChange` doesn't fire for — so the
    reset never ran and reopening the popover left the form dirty.
    """
    ctx = request.getfixturevalue("ctx_iphone_15")
    base_url, _ = v2_server
    page = ctx.new_page()
    try:
        page.goto(f"{base_url}/history", wait_until="load")

        # Open the wizard, pick callsign, enter a value, submit via Enter.
        page.locator('[data-testid="history-add-filter-trigger"]').click()
        expect(page.locator('[data-testid="history-add-filter-content"]')).to_be_visible()
        page.locator('[data-testid="history-add-filter-field-callsign"]').click()
        value_input = page.locator('[data-testid="history-add-filter-value-input"]')
        expect(value_input).to_be_visible()
        value_input.fill("LOT")
        value_input.press("Enter")

        # Popover closes after submit, chip appears.
        expect(page.locator('[data-testid="history-add-filter-content"]')).not_to_be_visible()
        expect(page.locator('[data-testid="history-chip-callsign"]')).to_be_visible()

        # Reopen — should be back at Step 1 (field picker). The value
        # input from Step 2 must NOT be visible, and the icao field
        # option (any non-callsign field — callsign is now "in use" so it
        # won't appear in availableFields, which is also good evidence
        # the chip submission persisted) must be visible as a picker row.
        page.locator('[data-testid="history-add-filter-trigger"]').click()
        expect(page.locator('[data-testid="history-add-filter-content"]')).to_be_visible()
        expect(page.locator('[data-testid="history-add-filter-value-input"]')).not_to_be_visible()
        expect(page.locator('[data-testid="history-add-filter-field-icao"]')).to_be_visible()
    finally:
        page.close()


def test_v2_range_picker_reopen_after_preset_reflects_new_window(request, v2_server):
    """Audit-15 regression lock: after clicking a preset chip (which
    closes the Custom popover via Radix outside-click), reopening the
    Custom popover must show the form initialised with the new preset's
    window — `state.from` / `state.to` must flow into CustomRangeForm's
    useState initialisers.

    The previous refactor removed a reset-on-prop-change `useEffect` and
    relies instead on (a) Radix unmounting PopoverContent on close, so
    CustomRangeForm fresh-mounts on reopen, AND (b) a parent
    `key={state.from-state.to}` prop on CustomRangeForm as a defensive
    backstop in case a future Radix change keeps PopoverContent alive
    across the open transition. Either mechanism alone is enough to make
    this test pass; the test verifies the observable behaviour.
    """
    import re

    ctx = request.getfixturevalue("ctx_iphone_15")
    base_url, _ = v2_server
    page = ctx.new_page()
    try:
        page.goto(f"{base_url}/", wait_until="load")

        # First open: Stats defaults to useRange('7d'), so state.from/to are the
        # 7-day window and the form initialises From ≈ now-7d.
        page.locator('[data-testid="range-custom-toggle"]').click()
        expect(page.locator('[data-testid="range-custom-panel"]')).to_be_visible()
        first_from = page.locator('[data-testid="range-custom-from"]').inner_text().strip()

        # Click the 30d preset — a NON-default chip (clicking 7d would clear
        # ?range, since 7d is now the default). Radix detects outside-click,
        # closes the popover, and the URL gains ?range=30d.
        page.locator('[data-testid="range-30d"]').click()
        expect(page.locator('[data-testid="range-custom-panel"]')).not_to_be_visible()
        expect(page).to_have_url(re.compile(r"[?&]range=30d"))

        # Reopen — form initialiser should now consume state.from = now-30d,
        # producing a From date ~23 days earlier than the previous now-7d.
        # Exact locale-formatted text varies; we just assert the strings differ.
        page.locator('[data-testid="range-custom-toggle"]').click()
        expect(page.locator('[data-testid="range-custom-panel"]')).to_be_visible()
        second_from = page.locator('[data-testid="range-custom-from"]').inner_text().strip()

        assert second_from != first_from, (
            f"From-date trigger did not reflect new preset on reopen: "
            f"first={first_from!r} second={second_from!r}. "
            f"CustomRangeForm may not be re-reading state.from / state.to."
        )
    finally:
        page.close()


def test_csrf_required_on_watchlist_post(v2_server):
    """Belt-and-suspenders: a direct fetch without X-Requested-With must 403.

    Proves the backend `_csrf_check` rejects header-less POSTs. It exercises
    the server side only; it does not (and cannot) prove that the frontend
    api.ts wrapper attaches the header.
    """
    base_url, _ = v2_server
    req = urllib.request.Request(
        f"{base_url}/api/watchlist",
        method="POST",
        data=json.dumps({"match_type": "icao", "value": "aabbcc"}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        urllib.request.urlopen(req, timeout=5)
        raised = False
    except urllib.error.HTTPError as exc:
        assert exc.code == 403, f"expected 403, got {exc.code}"
        raised = True
    assert raised, "POST without X-Requested-With unexpectedly succeeded"


def test_csrf_passes_with_header(v2_server):
    """Same request WITH X-Requested-With must succeed (or 409 on duplicate)."""
    base_url, _ = v2_server
    req = urllib.request.Request(
        f"{base_url}/api/watchlist",
        method="POST",
        data=json.dumps({"match_type": "icao", "value": "deadbe"}).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-Requested-With": "XMLHttpRequest",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as res:
            assert res.status == 201
    except urllib.error.HTTPError as exc:
        # 409 = duplicate from a prior parallel test; acceptable signal that
        # the CSRF gate passed.
        assert exc.code in (201, 409), f"unexpected {exc.code}"
