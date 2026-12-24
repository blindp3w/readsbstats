"""OutageLog: first failure, periodic reminder, recovery."""
from __future__ import annotations

import logging

import pytest

from readsbstats import outage_log


@pytest.fixture(autouse=True)
def setup(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(outage_log.time, "monotonic", lambda: clock[0])
    return clock


def test_logs_first_failure_then_reminders_then_the_end(setup, caplog):
    out = outage_log.OutageLog(logging.getLogger("t"), "feed down", every=600)
    with caplog.at_level(logging.INFO, logger="t"):
        out.ok()                                # nothing to report
        for _ in range(241):                    # 20 minutes at 5 s
            out.failed("no file")
            setup[0] += 5
        out.ok()
        out.ok()                                # reported once
        out.failed("again")                     # a new outage starts fresh
    assert [r.getMessage() for r in caplog.records] == [
        "feed down: no file",
        "feed down for 10 min: no file",
        "feed down for 20 min: no file",
        "feed down: over after 1205 s",
        "feed down: again",
    ]
