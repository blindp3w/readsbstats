"""
Playwright UI test fixtures.

``v2_server`` starts a real uvicorn on a temporary database with one flight and
yields (base_url, flight_id); ``vdl2_server`` is the same with VDL2 switched on
and a few messages. Both serve the built SPA under /stats, as nginx does.

One browser per engine (WebKit, Chromium) is shared by all device contexts.
"""
import contextlib
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Browser, Playwright

V2_TEST_PORT = 18081
VDL2_TEST_PORT = 18082
SERVER_STARTUP_TIMEOUT = 15


# ---------------------------------------------------------------------------
# DB seeding
# ---------------------------------------------------------------------------

def _seed_db(db_path: str) -> int:
    from readsbstats import database

    conn = database.connect(db_path)
    conn.executescript(database.DDL)
    database._migrate(conn)

    now = int(time.time())
    cur = conn.execute(
        """
        INSERT INTO flights
            (icao_hex, callsign, registration, aircraft_type, squawk,
             first_seen, last_seen, max_alt_baro, max_gs, max_distance_nm,
             max_distance_bearing, total_positions, adsb_positions,
             mlat_positions, primary_source,
             lat_min, lat_max, lon_min, lon_max)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            # squawk 7700: the Stats emergency pill only renders when its
            # count is > 0 (FlagBadgeStrip), so seed one to exercise it.
            "aabbcc", "LOT123", "SP-LRA", "B738", "7700",
            now - 3600, now - 600,
            35000, 450.0, 150.0, 90.0,
            3, 3, 0, "adsb",
            51.9, 52.5, 20.8, 21.3,
        ),
    )
    # Known to have no photo, so that no test waits for (or depends on) the
    # photo sites.
    conn.execute("INSERT INTO photos (icao_hex, fetched_at) VALUES ('aabbcc', ?)", (now,))
    conn.commit()
    flight_id = cur.lastrowid

    from tests._helpers import insert_position
    for ts, lat, lon, alt, gs in [
        (now - 3600, 52.10, 20.90, 30000, 420.0),
        (now - 2400, 52.25, 21.02, 35000, 450.0),
        (now -  600, 52.45, 21.25, 33000, 440.0),
    ]:
        insert_position(conn, flight_id, ts, lat=lat, lon=lon, alt_baro=alt,
                        gs=gs, source_type="adsb_icao")
    conn.commit()
    conn.close()
    return flight_id


def _wait_for_server(proc: subprocess.Popen, base_url: str, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    health_url = f"{base_url}/api/health"
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(
                f"Test server process exited early (code {proc.returncode}). "
                f"The port of {base_url} may already be in use."
            )
        try:
            if httpx.get(health_url, timeout=2.0).status_code == 200:
                return
        except httpx.TransportError:
            pass
        time.sleep(0.5)
    raise RuntimeError(f"Test server at {base_url} did not become ready within {timeout}s")


# ---------------------------------------------------------------------------
# Servers
# ---------------------------------------------------------------------------

# Set in the test servers, and must never appear in a page or an API answer.
# Not shaped like a real token on purpose: secret scanners report those.
SECRET_TELEGRAM_TOKEN = "fake-bot-id:fake-bot-secret-for-ui-tests"
SECRET_CHAT_ID = "-100555000111"


@contextlib.contextmanager
def _spa_server(port: int, tmpdir: str, **extra_env):
    """The built SPA behind /stats, without nginx: tests/ui/_v2_app.py strips
    the prefix, and the app itself runs with an empty root path so that its
    mounts match the bare paths."""
    repo_root = Path(__file__).resolve().parents[2]
    if not (repo_root / "frontend" / "dist" / "index.html").is_file():
        pytest.skip("frontend/dist not built — run `cd frontend && npm run build`")
    db_path = os.path.join(tmpdir, "test.db")
    flight_id = _seed_db(db_path)
    base_url = f"http://127.0.0.1:{port}/stats"
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "tests.ui._v2_app:app",
         "--host", "127.0.0.1", "--port", str(port)],
        env={
            **os.environ,
            "RSBS_DB_PATH":   db_path,
            "RSBS_ROOT_PATH": "",
            "RSBS_LAT":       "52.24199",
            "RSBS_LON":       "21.02872",
            # The web app only shows whether these are set; the collector sends.
            "RSBS_TELEGRAM_TOKEN":   SECRET_TELEGRAM_TOKEN,
            "RSBS_TELEGRAM_CHAT_ID": SECRET_CHAT_ID,
            **extra_env,
        },
        cwd=str(repo_root),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _wait_for_server(proc, base_url, timeout=SERVER_STARTUP_TIMEOUT)
        yield base_url, flight_id
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


@pytest.fixture(scope="session")
def v2_server():
    with tempfile.TemporaryDirectory(prefix="rsbs_v2_ui_") as tmpdir, \
            _spa_server(V2_TEST_PORT, tmpdir, RSBS_VDL2_ENABLED="0") as server:
        yield server


def _seed_vdl2(path: str) -> None:
    from readsbstats.vdl2 import db as vdl2_db

    conn = vdl2_db.connect(path)
    vdl2_db.ensure_schema(conn)
    now = int(time.time())
    common = {"icao_hex": "aabbcc", "registration": "SP-LRA", "flight": "LO0123",
              "freq": 136.975, "decoder": "dumpvdl2"}
    vdl2_db.insert_messages(conn, [
        {**common, "ts": now - 1200, "label": "H1", "body": "DEPART EPWA GATE 12"},
        {**common, "ts": now - 900, "label": "Q0"},
        {**common, "ts": now - 600, "icao_hex": "48af11", "registration": "SP-LVS",
         "flight": "LO0304", "label": "B9", "body": "ATIS REQUEST KRAKOW"},
    ])
    conn.commit()
    conn.close()


@pytest.fixture(scope="session")
def vdl2_server():
    with tempfile.TemporaryDirectory(prefix="rsbs_vdl2_ui_") as tmpdir:
        path = os.path.join(tmpdir, "vdl2.db")
        _seed_vdl2(path)
        with _spa_server(VDL2_TEST_PORT, tmpdir, RSBS_VDL2_ENABLED="1",
                         RSBS_VDL2_DB_PATH=path) as server:
            yield server


# ---------------------------------------------------------------------------
# Shared browser instances (one per engine, reused across device contexts)
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session")
def _webkit_browser(playwright: Playwright) -> Browser:
    browser = playwright.webkit.launch(headless=True)
    yield browser
    browser.close()


@pytest.fixture(scope="session")
def _chromium_browser(playwright: Playwright) -> Browser:
    browser = playwright.chromium.launch(headless=True)
    yield browser
    browser.close()


# ---------------------------------------------------------------------------
# Device context fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session")
def ctx_iphone_15(_webkit_browser: Browser, playwright: Playwright):
    ctx = _webkit_browser.new_context(**playwright.devices["iPhone 15"])
    yield ctx
    ctx.close()


@pytest.fixture(scope="session")
def ctx_iphone_15_pro_max(_webkit_browser: Browser, playwright: Playwright):
    ctx = _webkit_browser.new_context(**playwright.devices["iPhone 15 Pro Max"])
    yield ctx
    ctx.close()


@pytest.fixture(scope="session")
def ctx_ipad_pro_11(_webkit_browser: Browser, playwright: Playwright):
    ctx = _webkit_browser.new_context(**playwright.devices["iPad Pro 11"])
    yield ctx
    ctx.close()


@pytest.fixture(scope="session")
def ctx_pixel_7(_chromium_browser: Browser, playwright: Playwright):
    ctx = _chromium_browser.new_context(**playwright.devices["Pixel 7"])
    yield ctx
    ctx.close()


@pytest.fixture(scope="session")
def ctx_galaxy_s24(_chromium_browser: Browser, playwright: Playwright):
    ctx = _chromium_browser.new_context(**playwright.devices["Galaxy S24"])
    yield ctx
    ctx.close()


@pytest.fixture(scope="session")
def ctx_lenovo_tab_11(_chromium_browser: Browser):
    ctx = _chromium_browser.new_context(
        viewport={"width": 1180, "height": 820},
        device_scale_factor=1.75,
        is_mobile=True,
        has_touch=True,
        user_agent=(
            "Mozilla/5.0 (Linux; Android 14; Lenovo TB336FU) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
    )
    yield ctx
    ctx.close()
