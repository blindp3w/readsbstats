"""scripts/update.sh — deploy-script invariants that shellcheck can't see."""
from __future__ import annotations

import re
from pathlib import Path

UPDATE_SH = (Path(__file__).resolve().parents[1] / "scripts" / "update.sh").read_text()


def _pip_install_lines() -> list[str]:
    return [
        line.strip()
        for line in UPDATE_SH.splitlines()
        if re.search(r"venv/bin/pip\"? install", line) and not line.strip().startswith("#")
    ]


def test_requirements_and_package_install_in_one_pip_call():
    """Installing requirements.txt first, then `-e .`, made pip's post-install
    check compare the NEW pins against the still-installed OLD package metadata
    and print a spurious "readsbstats requires fastapi==<old>" conflict on
    every deploy that bumps a pin. One invocation resolves both together."""
    lines = _pip_install_lines()
    assert len(lines) == 1, f"expected a single pip install, got: {lines}"
    assert "-r" in lines[0] and "requirements.txt" in lines[0]
    assert "-e" in lines[0]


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
    install_sh = (Path(__file__).resolve().parents[1] / "scripts" / "install.sh").read_text()
    for text in (UPDATE_SH, install_sh):
        cmds = [c for c in _runuser_commands(text) if "venv/bin/python" in c]
        assert cmds
        for cmd in cmds:
            assert 'env RSBS_DATA_DIR="$DATA_DIR"' in cmd, cmd


# ---- A2611-48: stale-dist guard covers every build input -------------------

def _freshness_guard() -> str:
    start = UPDATE_SH.index("# ---- Validate frontend build freshness")
    end = UPDATE_SH.index("# ---- Backup database")
    return UPDATE_SH[start:end]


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
    script = f'set -euo pipefail\nSRC_DIR="{tmp_path}"\n' + _freshness_guard()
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
