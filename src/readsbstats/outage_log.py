"""Log a persistent failure without flooding the journal.

A loop that retries every few seconds would write the same warning thousands
of times a day. `OutageLog` writes the first failure, a reminder every
``every`` seconds while it lasts, and one line when it is over.
"""
from __future__ import annotations

import logging
import time


class OutageLog:
    def __init__(self, logger: logging.Logger, what: str, *, every: float = 600) -> None:
        self._log = logger
        self._what = what
        self._every = every
        self._since: float | None = None
        self._logged_at = 0.0

    def failed(self, detail: object) -> None:
        now = time.monotonic()
        if self._since is None:
            self._since = now
            self._log.warning("%s: %s", self._what, detail)
        elif now - self._logged_at >= self._every:
            self._log.warning("%s for %d min: %s",
                              self._what, (now - self._since) // 60, detail)
        else:
            return
        self._logged_at = now

    def ok(self) -> None:
        if self._since is None:
            return
        self._log.info("%s: over after %d s", self._what, time.monotonic() - self._since)
        self._since = None
