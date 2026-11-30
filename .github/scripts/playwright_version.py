"""Print the exact Playwright version pinned in pyproject.toml.

The CI `ui` job runs inside mcr.microsoft.com/playwright/python:v<version>-noble,
and that image only carries the browsers of one Playwright release. The
`playwright-version` job runs this script and passes the version to the `ui`
job's container image, so the pin in pyproject.toml is the only copy: a
Dependabot bump of `playwright==` moves the CI image with it.

Regex, not tomllib: tests/test_ci_workflow.py imports this on Python 3.10.
Exits non-zero unless there is exactly one `"playwright==X.Y.Z"` pin.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"
_PIN_RE = re.compile(r'"playwright==([^"]*)"')
_VERSION_RE = re.compile(r"\d+\.\d+\.\d+")


def pin_version(pyproject_text: str) -> str:
    pins = _PIN_RE.findall(pyproject_text)
    if len(pins) != 1:
        raise SystemExit(f"expected exactly one \"playwright==X.Y.Z\" pin in pyproject.toml, found {pins}")
    if not _VERSION_RE.fullmatch(pins[0]):
        raise SystemExit(f"playwright pin {pins[0]!r} is not X.Y.Z (the image tag needs an exact release)")
    return pins[0]


if __name__ == "__main__":
    print(pin_version(PYPROJECT.read_text()))
