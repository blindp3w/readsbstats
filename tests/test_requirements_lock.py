"""requirements.lock — the hashed, fully pinned install set used on the Pi.

install.sh / update.sh install requirements.lock with --require-hashes, then
the package itself with --no-deps. These tests keep the three places that name
versions (requirements.txt, pyproject.toml, requirements.lock) in agreement,
so a bump in one of them cannot silently deploy something else.
Regenerate the lock with scripts/lock_requirements.sh.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;\\]+)")


@pytest.fixture(autouse=True)
def setup():
    yield


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _requirements_txt() -> dict[str, str]:
    pins = {}
    for line in (ROOT / "requirements.txt").read_text().splitlines():
        m = _PIN.match(line.split("#", 1)[0].strip())
        if m:
            pins[_norm(m.group(1))] = m.group(2)
    return pins


def _pyproject() -> dict[str, str]:
    # tomllib is 3.11+; CI still runs 3.10, so read the one array by regex.
    text = (ROOT / "pyproject.toml").read_text()
    block = re.search(r"^dependencies = \[(.*?)^\]", text, re.S | re.M)
    assert block, "[project] dependencies array not found"
    deps = re.findall(r'^\s*"([^"]+)"', block.group(1), re.M)
    assert deps
    pins = {}
    for dep in deps:
        m = _PIN.match(dep.strip())
        assert m, f"pyproject dependency is not an exact pin: {dep!r}"
        pins[_norm(m.group(1))] = m.group(2)
    return pins


def _lock_entries() -> list[tuple[str, str, str]]:
    """(name, version, full requirement block incl. hash lines)."""
    text = (ROOT / "requirements.lock").read_text()
    entries = []
    for block in re.split(r"\n(?=[A-Za-z0-9])", text):
        m = _PIN.match(block)
        if m:
            entries.append((_norm(m.group(1)), m.group(2), block))
    return entries


def test_requirements_txt_and_pyproject_pin_the_same_versions():
    assert _requirements_txt() == _pyproject()


def test_lock_contains_every_top_level_pin_at_the_same_version():
    lock: dict[str, set[str]] = {}
    for name, ver, _ in _lock_entries():
        lock.setdefault(name, set()).add(ver)
    for name, ver in _requirements_txt().items():
        assert lock.get(name) == {ver}, (
            f"{name}=={ver} in requirements.txt, lock has {lock.get(name)}; "
            "run scripts/lock_requirements.sh")


def test_every_lock_entry_is_exactly_pinned_with_a_hash():
    entries = _lock_entries()
    assert len(entries) > len(_requirements_txt())  # transitive deps present
    for name, _, block in entries:
        assert "--hash=sha256:" in block, f"{name} has no hash"


def test_lock_has_no_unpinned_or_editable_lines():
    for line in (ROOT / "requirements.lock").read_text().splitlines():
        s = line.strip()
        if not s or s.startswith(("#", "--hash=")):
            continue
        assert _PIN.match(s), f"unexpected lock line: {line!r}"
