"""Playwright: the VDL2 page and the flight page's ACARS card, with VDL2 on."""
import pytest
from playwright.sync_api import expect

from tests.ui.test_mobile_smoke import DEVICES

pytestmark = pytest.mark.ui

ROWS = '[data-testid="vdl2-message-row"]'


@pytest.mark.parametrize("device_name", DEVICES)
def test_vdl2_page_shows_the_messages(request, vdl2_server, device_name):
    page = request.getfixturevalue(f"ctx_{device_name}").new_page()
    try:
        page.goto(f"{vdl2_server[0]}/vdl2", wait_until="load")
        expect(page.locator('[data-testid="vdl2-stat-total"]')).to_contain_text("3")
        rows = page.locator(ROWS)
        expect(rows).to_have_count(3)
        expect(rows.first).to_contain_text("ATIS REQUEST KRAKOW")      # newest first
        overflow = page.evaluate(
            "document.documentElement.scrollWidth - document.documentElement.clientWidth")
        assert overflow <= 1, f"horizontal overflow on {device_name}: {overflow}px"
    finally:
        page.close()


def test_vdl2_filter_asks_the_server_and_can_be_cleared(vdl2_server, ctx_pixel_7):
    page = ctx_pixel_7.new_page()
    try:
        page.goto(f"{vdl2_server[0]}/vdl2", wait_until="load")
        rows = page.locator(ROWS)
        expect(rows).to_have_count(3)
        with page.expect_response(lambda r: "/api/vdl2/messages" in r.url and "reg=SP-LRA" in r.url):
            page.locator('[data-testid="vdl2-reg"]').fill("SP-LRA")
        expect(rows).to_have_count(2)
        expect(page.locator(ROWS, has_text="KRAKOW")).to_have_count(0)
        page.locator('[data-testid="vdl2-clear"]').click()
        expect(rows).to_have_count(3)
    finally:
        page.close()


def test_flight_page_lists_the_flights_messages(vdl2_server, ctx_pixel_7):
    base_url, flight_id = vdl2_server
    page = ctx_pixel_7.new_page()
    try:
        page.goto(f"{base_url}/flight/{flight_id}", wait_until="load")
        card = page.locator('[data-testid="flight-acars-card"]')
        expect(card).to_contain_text("DEPART EPWA GATE 12")
        expect(card).not_to_contain_text("KRAKOW")                      # another aircraft
    finally:
        page.close()


def test_vdl2_page_says_that_it_is_off(v2_server, ctx_pixel_7):
    page = ctx_pixel_7.new_page()
    try:
        page.goto(f"{v2_server[0]}/vdl2", wait_until="load")
        expect(page.locator('[data-testid="vdl2-disabled"]')).to_be_visible()
        expect(page.locator(ROWS)).to_have_count(0)
    finally:
        page.close()
