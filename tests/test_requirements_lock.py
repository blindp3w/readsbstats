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


def _requirements_txt(name: str = "requirements.txt") -> dict[str, str]:
    pins = {}
    for line in (ROOT / name).read_text().splitlines():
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


LOCKS = {"requirements.txt": "requirements.lock",
         "requirements-build.txt": "requirements-build.lock"}


def _lock_entries(lock: str = "requirements.lock") -> list[tuple[str, str, str]]:
    """(name, version, full requirement block incl. hash lines)."""
    text = (ROOT / lock).read_text()
    entries = []
    for block in re.split(r"\n(?=[A-Za-z0-9])", text):
        m = _PIN.match(block)
        if m:
            entries.append((_norm(m.group(1)), m.group(2), block))
    return entries


def test_requirements_txt_and_pyproject_pin_the_same_versions():
    assert _requirements_txt() == _pyproject()


@pytest.mark.parametrize("src,lock", LOCKS.items())
def test_lock_contains_every_top_level_pin_at_the_same_version(src, lock):
    pins = _requirements_txt(src)
    assert pins
    locked: dict[str, set[str]] = {}
    for name, ver, _ in _lock_entries(lock):
        locked.setdefault(name, set()).add(ver)
    for name, ver in pins.items():
        assert locked.get(name) == {ver}, (
            f"{name}=={ver} in {src}, {lock} has {locked.get(name)}; "
            "run scripts/lock_requirements.sh")


def test_the_lock_has_transitive_packages():
    assert len(_lock_entries()) > len(_requirements_txt())


@pytest.mark.parametrize("lock", LOCKS.values())
def test_every_lock_entry_is_exactly_pinned_with_a_hash(lock):
    for name, _, block in _lock_entries(lock):
        assert "--hash=sha256:" in block, f"{name} has no hash"


@pytest.mark.parametrize("lock", LOCKS.values())
def test_lock_has_no_unpinned_or_editable_lines(lock):
    for line in (ROOT / lock).read_text().splitlines():
        s = line.strip()
        if not s or s.startswith(("#", "--hash=")):
            continue
        assert _PIN.match(s), f"unexpected lock line: {line!r}"


def test_build_lock_satisfies_the_build_system_of_the_package():
    """The deploy builds the package with --no-build-isolation, i.e. with this
    setuptools and nothing else, and pip does not check the requirement."""
    requires = re.search(r'^requires = \["setuptools>=([\d.]+)"\]$',
                         (ROOT / "pyproject.toml").read_text(), re.M)
    assert requires, "[build-system] requires must be setuptools only"
    pins = _requirements_txt("requirements-build.txt")
    assert set(pins) == {"pip", "setuptools"}
    as_tuple = lambda v: tuple(int(x) for x in v.split("."))  # noqa: E731
    assert as_tuple(pins["setuptools"]) >= as_tuple(requires.group(1))


# ---- scripts/lock_requirements.sh -------------------------------------------------
# Run with a fake `uv` that records its cwd and arguments, so the tests check the
# exact compile command without network access.

import datetime as _dt  # noqa: E402
import os  # noqa: E402
import shutil  # noqa: E402
import subprocess  # noqa: E402

LOCK_SH = ROOT / "scripts" / "lock_requirements.sh"


def _fake_uv(tmp_path) -> Path:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    uv = bindir / "uv"
    uv.write_text(f"""#!/usr/bin/env bash
pwd > '{tmp_path}/uv_cwd'
n=$(ls '{tmp_path}'/uv_args* 2>/dev/null | wc -l | tr -d ' ')
printf '%s\\n' "$@" > '{tmp_path}/uv_args'"${{n/#0/}}"
""")
    uv.chmod(0o755)
    return bindir


def _lock(tmp_path, *args, env_extra=None, path=None):
    env = {"PATH": path or f"{_fake_uv(tmp_path)}:{os.environ['PATH']}"}
    env.update(env_extra or {})
    return subprocess.run(["bash", str(LOCK_SH), *args], env=env,
                          capture_output=True, text=True)


def _repo(tmp_path, pins="fastapi==1.0.0\n# a comment\nhttpx==0.29.0  # inline\n\n"):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "requirements.txt").write_text(pins)
    return repo


def _args(tmp_path) -> list[str]:
    return (tmp_path / "uv_args").read_text().splitlines()


def _flag_values(args: list[str], flag: str) -> list[str]:
    return [args[i + 1] for i, a in enumerate(args) if a == flag]


def test_lock_script_compiles_in_the_given_root(tmp_path):
    repo = _repo(tmp_path)
    r = _lock(tmp_path, str(repo))
    assert r.returncode == 0, r.stderr
    assert Path((tmp_path / "uv_cwd").read_text().strip()).resolve() == repo.resolve()
    args = _args(tmp_path)
    assert args[:3] == ["pip", "compile", "requirements.txt"]
    # --no-build: resolving must never run third-party build code (A2612-74).
    for flag in ("--universal", "--generate-hashes", "--no-build"):
        assert flag in args
    assert _flag_values(args, "--python-version") == ["3.10"]
    assert _flag_values(args, "-o") == ["requirements.lock"]
    cutoff = _dt.date.today() - _dt.timedelta(days=14)
    assert _flag_values(args, "--exclude-newer") == [cutoff.isoformat()]


def test_lock_script_exempts_each_top_level_pin_once(tmp_path):
    repo = _repo(tmp_path)
    assert _lock(tmp_path, str(repo)).returncode == 0
    exempt = _flag_values(_args(tmp_path), "--exclude-newer-package")
    assert sorted(e.split("=")[0] for e in exempt) == ["fastapi", "httpx"]


def test_lock_script_compiles_the_build_requirements_too(tmp_path):
    repo = _repo(tmp_path)
    (repo / "requirements-build.txt").write_text("pip==1.0\nsetuptools==2.0\n")
    r = _lock(tmp_path, str(repo))
    assert r.returncode == 0, r.stderr
    args = (tmp_path / "uv_args1").read_text().splitlines()
    assert args[:3] == ["pip", "compile", "requirements-build.txt"]
    assert _flag_values(args, "-o") == ["requirements-build.lock"]
    assert "--no-build" in args and "--generate-hashes" in args
    exempt = _flag_values(args, "--exclude-newer-package")
    assert sorted(e.split("=")[0] for e in exempt) == ["pip", "setuptools"]
    first = _flag_values(_args(tmp_path), "--exclude-newer-package")
    assert sorted(e.split("=")[0] for e in first) == ["fastapi", "httpx"]


def test_lock_exempt_env_adds_extra_packages(tmp_path):
    """Escape hatch for an urgent security fix in an indirect dependency that
    the 14-day cutoff would otherwise hold back."""
    repo = _repo(tmp_path)
    r = _lock(tmp_path, str(repo), env_extra={"LOCK_EXEMPT": "starlette  h11"})
    assert r.returncode == 0, r.stderr
    exempt = [e.split("=")[0] for e in _flag_values(_args(tmp_path), "--exclude-newer-package")]
    assert sorted(exempt) == ["fastapi", "h11", "httpx", "starlette"]


def test_lock_script_defaults_to_its_own_repo(tmp_path):
    r = _lock(tmp_path)
    assert r.returncode == 0, r.stderr
    assert Path((tmp_path / "uv_cwd").read_text().strip()).resolve() == ROOT.resolve()


def test_lock_script_refuses_a_root_without_requirements(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    r = _lock(tmp_path, str(empty))
    assert r.returncode == 1
    assert "requirements.txt" in r.stderr
    assert not (tmp_path / "uv_args").exists()


def test_lock_script_needs_uv(tmp_path):
    bindir = tmp_path / "nouv"
    bindir.mkdir()
    for tool in ("bash", "dirname", "python3"):
        src = shutil.which(tool)
        if src:
            (bindir / tool).symlink_to(src)
    r = _lock(tmp_path, str(_repo(tmp_path)), path=str(bindir))
    assert r.returncode == 1
    assert "uv is required" in r.stderr
