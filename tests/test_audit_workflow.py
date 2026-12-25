"""Invariants of .github/workflows/audit.yml (A2612-73).

GitHub's dependency graph does not read requirements.lock, so nothing reported
known vulnerabilities in indirect Python packages.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "audit.yml"


@pytest.fixture(autouse=True)
def setup():
    yield


def _job(name: str) -> str:
    m = re.search(rf"^  {name}:\n(.*?)(?=^  [a-z][\w-]*:\n|\Z)", WORKFLOW.read_text(), re.M | re.S)
    assert m, f"job {name!r} not found"
    return m.group(1)


def test_runs_weekly_and_by_hand():
    on = re.search(r"^on:\n(.*?)(?=^\S)", WORKFLOW.read_text(), re.M | re.S).group(1)
    assert re.search(r"schedule:\n(\s+#.*\n)*\s+- cron: '\d+ \d+ \* \* \d'", on)
    assert "workflow_dispatch:" in on


def test_python_audit_reads_every_lock_and_fails_on_a_skipped_package():
    run = _job("python")
    assert re.search(r"--from pip-audit==\d+\.\d+\.\d+ pip-audit", run)
    for lock in ROOT.glob("requirements*.lock"):
        assert f"-r {lock.name}" in run
    # --strict: a package that cannot be checked is an error, not a footnote.
    for flag in ("--strict", "--require-hashes", "--disable-pip"):
        assert flag in run


def test_npm_audit_covers_what_ships():
    assert "npm audit --omit=dev" in _job("npm")


def test_read_only_and_pinned():
    text = WORKFLOW.read_text()
    assert re.search(r"^permissions:\n  contents: read\n", text, re.M)
    assert "secrets." not in text and not re.search(r":\s*write\b", text)
    uses = re.findall(r"uses: (\S+)(.*)", text)
    assert uses
    for ref, comment in uses:
        assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", ref), ref
        assert re.search(r"# v\d", comment), ref
    assert text.count("actions/checkout@") == text.count("persist-credentials: false")
