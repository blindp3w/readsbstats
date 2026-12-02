"""Suite-wide pytest fixtures."""

import pytest


@pytest.fixture(autouse=True)
def _reset_notifier_telegram_cache(monkeypatch):
    """``notifier.telegram_enabled()`` caches its validation result in two
    module globals. Reset them around every test so the outcome never depends
    on which test ran first (monkeypatch restores the originals on teardown,
    and the originals are the pristine ``None`` / ``False``)."""
    from readsbstats import notifier
    monkeypatch.setattr(notifier, "_tg_enabled", None)
    monkeypatch.setattr(notifier, "_tg_validated", False)
    yield


@pytest.fixture(autouse=True)
def _no_map_prewarmer(monkeypatch):
    """The ``web`` lifespan starts a map-cache prewarmer thread when
    ``config.PREWARM_MAP_CACHE`` is true. It scans the shared in-memory test
    connection from another thread, and teardown then waits in
    ``_stop_prewarmer``. Turn it off for every test so no ``TestClient`` starts
    one. Tests that exercise the prewarmer call ``cache._start_prewarmer``
    directly, which ignores this flag."""
    from readsbstats import config
    monkeypatch.setattr(config, "PREWARM_MAP_CACHE", False)
    yield


@pytest.fixture(autouse=True)
def _reset_photo_retry_gate():
    """``api/_photos._photo_retry`` (A2611-R01) and ``photo_sources._type_retry``
    (A2611-R13) are process-global state: a gate left by one test would make a
    later test for the same ICAO / type skip its upstream call. Lazy import like
    the other fixtures here."""
    from readsbstats import photo_sources
    from readsbstats.api import _photos
    _photos._photo_retry.clear()
    photo_sources._type_retry.clear()
    yield
    _photos._photo_retry.clear()
    photo_sources._type_retry.clear()


@pytest.fixture(scope="session", autouse=True)
def _close_shared_event_loop():
    """Close the loop behind ``tests._helpers.run_async`` at session end so no
    unclosed-loop ResourceWarning is emitted."""
    yield
    from tests._helpers import close_async_loop
    close_async_loop()


@pytest.fixture
def tz(monkeypatch):
    """Factory ``tz("Europe/Warsaw")``: switch the process time zone for one test.

    Sets ``TZ`` and calls ``time.tzset()`` so ``datetime.timestamp()`` and
    SQLite's ``'localtime'`` follow it. Teardown restores the previous ``TZ``
    (or unsets it) and calls ``tzset()`` again.
    """
    import os
    import time

    previous = os.environ.get("TZ")

    def _set(name: str) -> None:
        monkeypatch.setenv("TZ", name)
        time.tzset()

    yield _set

    if previous is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = previous
    time.tzset()
