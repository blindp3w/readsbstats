"""CI workflow invariants for the Playwright UI job.

The UI suite runs inside the official Playwright image, which ships the
browsers and their system libraries, so CI never apt-installs them (the Azure
apt mirror behind `playwright install --with-deps` was slow enough to time
the job out, and the retry around it could not work: the timed-out apt-get
ran as root and kept the dpkg lock).

The image's browser builds only match one Playwright release, so the Python
package is pinned exactly in pyproject.toml, and the UI job derives its image
tag from that pin (`.github/scripts/playwright_version.py` → the
`playwright-version` job output). A Dependabot bump of the pin therefore moves
the image with it; there is no second copy of the version to keep in sync.
"""
from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "test.yml"
PYPROJECT = ROOT / "pyproject.toml"
SCRIPT = ROOT / ".github" / "scripts" / "playwright_version.py"

_PIN_RE = re.compile(r'"playwright==(\d+\.\d+\.\d+)"')
_IMAGE_EXPR = ("image: mcr.microsoft.com/playwright/python:"
               "v${{ needs.playwright-version.outputs.version }}-noble")


def _load_script():
    spec = importlib.util.spec_from_file_location("playwright_version", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _job_block(name: str) -> str:
    """Text of one top-level job in test.yml (from `  name:` to the next job)."""
    text = WORKFLOW.read_text()
    m = re.search(rf"^  {re.escape(name)}:\n(.*?)(?=^  [a-z][\w-]*:\n|\Z)", text, re.M | re.S)
    assert m, f"job {name!r} not found in test.yml"
    return m.group(1)


def test_playwright_pin_is_exact():
    assert len(_PIN_RE.findall(PYPROJECT.read_text())) == 1, \
        'pyproject ui-tests must pin "playwright==X.Y.Z" (the image only carries that release\'s browsers)'


def test_script_reads_the_pin():
    pin = _PIN_RE.findall(PYPROJECT.read_text())[0]
    assert _load_script().pin_version(PYPROJECT.read_text()) == pin


def test_script_cli_prints_only_the_version():
    out = subprocess.run([sys.executable, str(SCRIPT)], cwd=ROOT, capture_output=True,
                         text=True, check=True).stdout
    assert re.fullmatch(r"\d+\.\d+\.\d+\n", out), repr(out)


@pytest.mark.parametrize("text", [
    "",                                                   # no pin
    '"playwright>=1.65.2"',                               # not exact
    '"playwright==1.65.2", "playwright==1.66.0"',         # two pins
    '"playwright==1.65"',                                 # not X.Y.Z
])
def test_script_rejects_anything_but_one_exact_pin(text):
    with pytest.raises(SystemExit):
        _load_script().pin_version(text)


def test_ui_image_tag_comes_from_the_pin():
    ui = _job_block("ui")
    assert _IMAGE_EXPR in ui
    assert re.search(r"^    needs: \[?playwright-version\]?\s*$", ui, re.M), "ui must need playwright-version"
    # no hard-coded tag anywhere in the workflow
    assert not re.search(r"playwright/python:v\d", WORKFLOW.read_text())


def test_version_job_runs_the_script_and_exports_it():
    job = _job_block("playwright-version")
    assert "version: ${{ steps.pin.outputs.version }}" in job
    assert "python3 .github/scripts/playwright_version.py" in job
    assert '>> "$GITHUB_OUTPUT"' in job


def test_workflow_never_installs_browsers():
    # No `playwright install` (with or without --with-deps): the image has them.
    assert "playwright install" not in WORKFLOW.read_text()


# ---- coverage gate -----------------------------------------------------------

def test_coverage_measures_every_script_and_branches():
    """The gate used to measure src/ only: a script that changes the database
    could lose all its tests without CI noticing."""
    section = PYPROJECT.read_text().split("[tool.coverage.run]", 1)[1].split("\n[", 1)[0]
    assert re.search(r'^source = \["src/readsbstats", "scripts"\]$', section, re.M)
    assert re.search(r"^branch = true$", section, re.M)


def test_ci_uses_the_configured_coverage_scope():
    runs = [ln.strip() for ln in WORKFLOW.read_text().splitlines()
            if "--cov-fail-under" in ln]
    # A bare --cov takes the scope from pyproject.toml; --cov=NAME replaces it.
    assert runs == ["run: pytest --cov --cov-report=term-missing --cov-fail-under=95"]
