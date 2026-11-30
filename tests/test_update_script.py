"""scripts/update.sh — deploy-script invariants that shellcheck can't see."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LIB = ROOT / "scripts" / "_deploy_lib.sh"
UPDATE_SH = (ROOT / "scripts" / "update.sh").read_text()
INSTALL_SH = (ROOT / "scripts" / "install.sh").read_text()


@pytest.fixture(autouse=True)
def setup():
    yield


def _pip_install_lines_of(text: str) -> list[str]:
    return [
        line.strip()
        for line in text.splitlines()
        if re.search(r"venv/bin/pip\"? install", line) and not line.strip().startswith("#")
        and "--upgrade pip" not in line
    ]


@pytest.mark.parametrize("name", ["update.sh", "install.sh"])
def test_deps_come_from_the_hashed_lock_then_package_without_deps(name):
    """Only the top-level pins used to be fixed: starlette, pydantic, anyio...
    floated to whatever PyPI had on deploy day. The lock pins all of them with
    hashes; the package itself goes in with --no-deps so it cannot pull
    anything outside the lock, and `pip check` fails the deploy if the lock
    and the package's own pins disagree.

    The lock step passes --no-warn-conflicts: on an update the still-installed
    OLD readsbstats metadata pins the old versions, which used to print a
    spurious "readsbstats requires fastapi==<old>" on every bump. The real
    check is the `pip check` that follows the package install."""
    text = UPDATE_SH if name == "update.sh" else INSTALL_SH
    lines = _pip_install_lines_of(text)
    assert len(lines) == 2, lines
    lock, pkg = lines
    assert "--require-hashes" in lock and '"$APP_DIR/requirements.lock"' in lock
    assert "--no-warn-conflicts" in lock
    assert "--no-deps" in pkg and '-e "$APP_DIR"' in pkg
    assert "requirements.txt" not in lock + pkg
    check = text.index('venv/bin/pip" check')
    assert text.index(pkg) < check


def test_update_installs_units_by_rendering_not_copying():
    """The mcp (and every other) unit is installed through render_units, which
    substitutes @DATA_DIR@; a plain `cp` would ship the literal placeholder."""
    assert 'render_units "$DATA_DIR" "$APP_DIR/systemd"' in UPDATE_SH
    assert not re.search(r'^\s*cp "\$APP_DIR/systemd/[^"]*\.(service|timer)"',
                         UPDATE_SH, re.M)


def test_update_resolves_data_dir_before_backup_rsync_and_migration():
    resolve = UPDATE_SH.index("\nresolve_data_dir\n")
    for marker in ("VACUUM INTO", "rsync -a --delete", "migrate_v6.py"):
        assert resolve < UPDATE_SH.index(marker), marker
    assert 'DB_FILE="$DATA_DIR/history.db"' in UPDATE_SH
    assert "Data dir: $DATA_DIR (source: $DATA_DIR_SOURCE)" in UPDATE_SH


def test_update_aborts_for_an_existing_install_without_history_db():
    guard = re.search(
        r'if \[\[ -f "\$UNIT_DEST/readsbstats-collector\.service" '
        r'&& ! -f "\$DB_FILE" \]\]; then.*?exit 1\nfi', UPDATE_SH, re.S)
    assert guard, "missing-history.db guard not found"
    assert guard.start() < UPDATE_SH.index("VACUUM INTO")
    assert "RSBS_DATA_DIR" in guard.group(0)


def test_update_restarts_mcp_only_if_active_and_after_web():
    block = re.search(
        r"if systemctl is-active --quiet readsbstats-mcp; then\n"
        r"\s+systemctl restart readsbstats-mcp\n\s*fi",
        UPDATE_SH)
    assert block, "mcp restart must be guarded by is-active"
    # Every restart of the unit lives inside that guarded block.
    assert UPDATE_SH.count("systemctl restart readsbstats-mcp") == 1
    web = UPDATE_SH.index("systemctl restart readsbstats-collector readsbstats-web")
    assert web < block.start()


def test_install_sh_installs_mcp_unit_without_enabling():
    sh = (Path(__file__).resolve().parents[1] / "scripts" / "install.sh").read_text()
    # Installed by rendering the whole systemd/ dir (no per-unit cp).
    assert 'render_units "$DATA_DIR" "$APP_DIR/systemd"' in sh
    assert "readsbstats-mcp" in sh  # opt-in comment block stays
    assert not re.search(r"^[^#\n]*enable[^#\n]*readsbstats-mcp", sh, re.M)


def _runuser_commands(text: str) -> list[str]:
    """Each `runuser ...` command with its `\\` continuation lines joined."""
    cmds, cur = [], None
    for line in text.splitlines():
        s = line.strip()
        if cur is None and s.startswith("runuser "):
            cur = s
        elif cur is not None:
            cur += " " + s
        else:
            continue
        if not cur.endswith("\\"):
            cmds.append(cur)
            cur = None
    return cmds


def test_runuser_python_gets_the_data_dir():
    """runuser does not read readsbstats.env, so a Python command it starts
    would fall back to the default /var/lib/readsbstats and miss (or worse,
    create) the database. Every one must be handed the resolved data dir."""
    # install.sh now imports through the updater unit (Environment= carries
    # the data dir) and may have no runuser call at all; update.sh has some.
    assert [c for c in _runuser_commands(UPDATE_SH) if "venv/bin/python" in c]
    for text in (UPDATE_SH, INSTALL_SH):
        cmds = [c for c in _runuser_commands(text) if "venv/bin/python" in c]
        for cmd in cmds:
            assert 'env RSBS_DATA_DIR="$DATA_DIR"' in cmd, cmd


# ---- A2611-48: stale-dist guard covers every build input -------------------
# The guard is check_frontend_dist in _deploy_lib.sh, shared by both scripts.

def _run_guard(tmp_path, touched: "str | tuple[str, ...] | None") -> "subprocess.CompletedProcess":
    """Run update.sh's freshness block against a fake source tree where every
    input is older than dist/index.html, except `touched` (newer; one path or
    several)."""
    import os
    import subprocess

    fe = tmp_path / "frontend"
    (fe / "src").mkdir(parents=True)
    (fe / "public").mkdir()
    (fe / "dist").mkdir()
    files = {
        "src/main.tsx": "", "public/favicon.svg": "", "index.html": "",
        "vite.config.ts": "", "package.json": "{}", "package-lock.json": "{}",
        "tsconfig.json": "{}", "tsconfig.app.json": "{}", "tsconfig.node.json": "{}",
    }
    for rel, body in files.items():
        (fe / rel).write_text(body)
        os.utime(fe / rel, (1_000_000, 1_000_000))
    for d in (fe / "src", fe / "public"):          # dir mtimes count too
        os.utime(d, (1_000_000, 1_000_000))
    dist = fe / "dist" / "index.html"
    dist.write_text("")
    os.utime(dist, (2_000_000, 2_000_000))
    for rel in ((touched,) if isinstance(touched, str) else (touched or ())):
        os.utime(fe / rel, (3_000_000, 3_000_000))
    return _check_dist(tmp_path)


def _check_dist(src: Path) -> "subprocess.CompletedProcess":
    """The guard as install.sh / update.sh call it (set -e + ERR trap active,
    so a non-zero return must surface as exit 1 with the message, not as the
    trap's generic line)."""
    import subprocess

    script = (
        "set -euo pipefail\n"
        "trap 'echo TRAPPED >&2' ERR\n"
        f"source '{LIB}'\n"
        f'check_frontend_dist "{src}" || exit 1\n'
    )
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True)


def test_freshness_guard_passes_when_dist_is_newest(tmp_path):
    r = _run_guard(tmp_path, None)
    assert r.returncode == 0, r.stderr


import pytest  # noqa: E402


@pytest.mark.parametrize("rel", [
    "src/main.tsx", "package-lock.json",
    "index.html", "public/favicon.svg", "vite.config.ts", "package.json",
    "tsconfig.json", "tsconfig.app.json", "tsconfig.node.json",
])
def test_freshness_guard_refuses_stale_dist(tmp_path, rel):
    r = _run_guard(tmp_path, rel)
    assert r.returncode == 1, f"{rel} newer than dist must abort; stderr={r.stderr!r}"
    assert "npm run build" in r.stderr


def test_freshness_guard_reports_when_several_inputs_are_stale(tmp_path):
    """A typical forgotten rebuild touches several inputs at once (src/ and
    package.json). Under `set -euo pipefail` a `find … | head -n 1` pipeline
    dies with SIGPIPE (exit 141) once head exits, so the guard must still
    exit 1 WITH its 'rebuild first' message, not via the ERR trap."""
    r = _run_guard(tmp_path, ("src/main.tsx", "package.json"))
    assert r.returncode == 1, f"rc={r.returncode} stderr={r.stderr!r}"
    assert "npm run build" in r.stderr


def test_freshness_guard_refuses_a_missing_dist(tmp_path):
    (tmp_path / "frontend" / "src").mkdir(parents=True)
    r = _check_dist(tmp_path)
    assert r.returncode == 1
    assert "npm run build" in r.stderr
    assert "TRAPPED" not in r.stderr


def test_freshness_guard_refuses_a_tree_without_frontend(tmp_path):
    """No frontend/ at all would install a UI-less app behind nginx."""
    r = _check_dist(tmp_path)
    assert r.returncode == 1
    assert "frontend/dist" in r.stderr


def test_freshness_guard_accepts_a_dist_only_tree(tmp_path):
    """A tree that ships the built dist/ without its sources has nothing to
    compare against; the dist is taken as is."""
    (tmp_path / "frontend" / "dist").mkdir(parents=True)
    (tmp_path / "frontend" / "dist" / "index.html").write_text("")
    r = _check_dist(tmp_path)
    assert r.returncode == 0, r.stderr


@pytest.mark.parametrize("name", ["update.sh", "install.sh"])
def test_both_scripts_check_the_dist_before_copying(name):
    text = UPDATE_SH if name == "update.sh" else INSTALL_SH
    call = text.index('check_frontend_dist "$SRC_DIR" || exit 1')
    assert call < text.index("rsync -a --delete")


# ---- install.sh: first DB import must not race the collector ---------------

def test_install_imports_the_db_through_the_updater_unit_before_the_collector_runs():
    """db_updater swaps a ~620k-row staging table in one write transaction;
    running it next to a live collector gives "database is locked" (update.sh
    stops the collector for it). install.sh used to start the collector and
    THEN run db_updater. The updater unit stops the collector, imports, and
    starts it again, so install.sh uses it and starts nothing beforehand."""
    assert not re.search(r"^[^#\n]*enable --now[^#\n]*readsbstats-(collector|web)",
                         INSTALL_SH, re.M)
    upd = INSTALL_SH.index("systemctl start readsbstats-updater.service")
    assert INSTALL_SH.index("systemctl daemon-reload") < upd
    assert upd < INSTALL_SH.index("systemctl start readsbstats-collector.service")
    assert upd < INSTALL_SH.index("systemctl restart readsbstats-web.service")
    assert "-m readsbstats.db_updater" not in INSTALL_SH
    assert re.search(r"^systemctl enable readsbstats-collector\.service readsbstats-web\.service$",
                     INSTALL_SH, re.M)


# ---- post-restart health check ------------------------------------------------

def test_update_waits_for_web_health_after_the_restart():
    restart = UPDATE_SH.index("systemctl restart readsbstats-collector readsbstats-web")
    wait = UPDATE_SH.index("wait_for_web_health || exit 1")
    assert restart < wait
    assert "sleep 2" not in UPDATE_SH


def test_install_waits_for_web_health_after_starting_web():
    start = INSTALL_SH.index("systemctl restart readsbstats-web.service")
    assert start < INSTALL_SH.index("wait_for_web_health || exit 1")
