"""Shared input-normalization helpers for untrusted upstream data.

Three modules used to repeat near-identical isinstance + strip + cap
patterns when accepting values from external feeds (readsb's
``aircraft.json``, ``stats.json``, the airplanes.live area API):

* ``collector._cap`` for feed strings on flights/positions rows
* ``adsbx_enricher._parse_area_response`` for r/t/desc on adsbx_overrides
* ``metrics_collector._parse_stats`` for numeric scalars on receiver_stats

This module centralises the two non-trivial ones:

* :func:`clean_short_text` — bounded-string coercion: returns ``None`` for
  any non-string or empty-after-cleaning value; otherwise the value with
  C0/C1 control characters removed, stripped, truncated to ``limit``
  characters (an oversized value is truncated, not rejected) and
  right-stripped again.
* :func:`coerce_metric_scalar` — numeric coercion safe for SQLite binding:
  returns ``None`` for ``bool``, ``None``, dict/list/other containers,
  non-finite floats, or ints outside SQLite's signed 64-bit range.

It is also the canonical home for coordinate/identifier validators used at
the boundary by config / route_enricher / vdl2-normalize / watchlist:
:func:`valid_lat`, :func:`valid_lon`, :func:`valid_icao_hex`,
:func:`valid_icao_code`.

Audit 2026-05-31 — PY-3 / PY-4 / PY-10. Audit 2026-06-06 — SEC-2 / WS-2a.
"""
from __future__ import annotations

import math
import re
import unicodedata

SQLITE_INT_MIN = -(2**63)
SQLITE_INT_MAX = 2**63 - 1

# C0 controls (minus \t \n \r), DEL, and C1 controls. Stripped from any
# short-text field so NUL/ESC/etc. never reach the DB/UI/logs (SEC-2).
# \t (0x09), \n (0x0a), \r (0x0d) are deliberately PRESERVED — clean_short_text
# also cleans multi-line VDL2/ACARS message bodies (vdl2/normalize.py), where
# tabs and newlines are legitimate content.
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def clean_short_text(value: object, limit: int) -> str | None:
    r"""Return *value* as a cleaned, length-capped string, or ``None`` for
    any non-string / empty / unusable input.

    A non-string value (dict, list, int, ``None``) becomes ``None`` so a
    malformed feed field never reaches a SQLite TEXT binding as a non-str
    type (which would raise and roll back the surrounding write).

    Order matters (A2611-43): C0/C1 control characters (NUL, ESC, DEL, …) are
    removed FIRST so they never reach the DB/UI/logs (SEC-2) and cannot shield
    whitespace from the strip (``"D-AIBF \x00"`` -> ``"D-AIBF"``); then the
    value is stripped; an empty result is ``None``; then it is truncated to
    *limit* and right-stripped so a cut never ends on a space. An oversized
    value is truncated, not rejected. ``\t``/``\n``/``\r`` are preserved
    inside the text — this also normalises multi-line VDL2/ACARS bodies.
    """
    if not isinstance(value, str):
        return None
    value = _CONTROL_RE.sub("", value).strip()
    if not value:
        return None
    return value[:limit].rstrip()


# Characters that show nothing but are not in Unicode's format category:
# combining grapheme joiner, Hangul and Khmer fillers, variation selectors.
_BLANK_RE = re.compile("[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u3164\uffa0"
                       "\ufe00-\ufe0f\U000e0100-\U000e01ef]")


def strip_invisible(value: str) -> str:
    """Remove characters a reader cannot see: format characters (zero-width,
    text direction, tag letters), blank fillers, private use and lone
    surrogates. For text handed to a language model, where hidden characters
    can carry instructions."""
    return "".join(ch for ch in _BLANK_RE.sub("", value)
                   if unicodedata.category(ch) not in ("Cf", "Co", "Cs"))


def coerce_metric_scalar(value: object) -> int | float | None:
    """Return *value* if it is a finite, SQLite-bind-safe numeric scalar;
    otherwise ``None``.

    Rejects (returns ``None`` for):

    * ``bool`` — Python booleans are an ``int`` subclass; silently storing
      ``True``/``False`` as ``1``/``0`` would mask an upstream schema flip
      from numeric to boolean. We treat that as malformed.
    * ``None`` — already absent.
    * dict / list / tuple / other containers — schema drift.
    * Non-finite floats (``inf``, ``-inf``, ``nan``) — SQLite stores these
      as text in some configurations and they break ``AVG``/``SUM``.
    * Integers outside SQLite's signed 64-bit range — binding raises
      ``OverflowError`` and aborts the whole row.
    * Strings — the receiver_stats schema is numeric-only; a string value
      means the upstream JSON shape has changed.
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if SQLITE_INT_MIN <= value <= SQLITE_INT_MAX else None
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return None


def valid_lat(value: object) -> float | None:
    """Latitude coerced to float in [-90, 90], else None.

    Accepts int/float/numeric-str; rejects bool/NaN/inf/out-of-range/None.
    ``bool`` is rejected explicitly (it is an ``int`` subclass, so ``True``
    would otherwise coerce to the in-range ``1.0``).
    """
    if isinstance(value, bool):
        return None
    try:
        f = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):   # OverflowError: int too large for float
        return None
    return f if math.isfinite(f) and -90.0 <= f <= 90.0 else None


def valid_lon(value: object) -> float | None:
    """Longitude coerced to float in [-180, 180], else None.

    Same coercion/rejection rules as :func:`valid_lat`, with the wider bound.
    """
    if isinstance(value, bool):
        return None
    try:
        f = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):   # OverflowError: int too large for float
        return None
    return f if math.isfinite(f) and -180.0 <= f <= 180.0 else None


def valid_icao_hex(value: object) -> str | None:
    """A 24-bit Mode-S hex address: exactly 6 hex digits, lowercased. Else None.

    Must REJECT (not truncate) over-length input, so this does NOT route
    through :func:`clean_short_text`'s length cap.
    """
    if not isinstance(value, str):
        return None
    s = value.strip().lower()
    return s if len(s) == 6 and all(c in "0123456789abcdef" for c in s) else None


_WATCH_VALUE_RES: dict[str, re.Pattern[str]] = {
    "registration":    re.compile(r"[a-z0-9-]{1,12}"),
    "callsign_prefix": re.compile(r"[a-z0-9]{1,8}"),
}


def valid_watch_value(match_type: object, value: object) -> str | None:
    """A watchlist value that can actually match, per *match_type*. Returns the
    normalised (stripped, lowercased) value, or None when it is invalid.

    ``icao`` = :func:`valid_icao_hex`; ``registration`` = 1-12 of ``[a-z0-9-]``;
    ``callsign_prefix`` = 1-8 of ``[a-z0-9]``; any other match_type is rejected.
    Single source of truth for the web API (``api/watchlist.py``), the
    Telegram ``/watch`` command and the collector, which re-normalises stored
    rows on load and skips invalid ones (see :func:`watch_matches`) — values
    the collector can never match (HTML metacharacters, spaces, over-length)
    are refused at both doors.
    """
    if not isinstance(value, str):
        return None
    if match_type == "icao":
        return valid_icao_hex(value)
    pat = _WATCH_VALUE_RES.get(match_type) if isinstance(match_type, str) else None
    if pat is None:
        return None
    s = value.strip().lower()
    return s if pat.fullmatch(s) else None


def watch_matches(
    match_type: str,
    value: str,
    *,
    icao: object = None,
    registration: object = None,
    callsign: object = None,
) -> bool:
    """Whether one watchlist entry matches an aircraft (A26-FU-1).

    *value* must already be normalised by :func:`valid_watch_value`; the
    aircraft side gets the same treatment (stripped, lowercased), so a feed
    value with stray whitespace or case still matches. ``icao`` and
    ``registration`` compare exactly, ``callsign_prefix`` by prefix. An empty
    *value* never matches (``startswith("")`` would match every callsign).
    """
    if not value:
        return False
    observed = {"icao": icao, "registration": registration,
                "callsign_prefix": callsign}.get(match_type)
    if not isinstance(observed, str):
        return False
    observed = observed.strip().lower()
    if match_type == "callsign_prefix":
        return observed.startswith(value)
    return observed == value


def valid_icao_code(value: object, n: int = 4) -> str | None:
    """An ICAO (``n=4``) / IATA (``n=3``) airport code: exactly *n* uppercase
    ASCII alphanumerics. Else None.
    """
    if not isinstance(value, str):
        return None
    s = value.strip().upper()
    return s if re.fullmatch(rf"[A-Z0-9]{{{n}}}", s) else None
