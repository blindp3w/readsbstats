"""scripts/_deploy_lib.sh — data-dir resolution and unit rendering.

The library is sourced by install.sh / update.sh as root on the Pi; here it is
exercised through bash with RSBS_ENV_FILE / UNIT_DEST pointing into tmp_path.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LIB = ROOT / "scripts" / "_deploy_lib.sh"
SYSTEMD = ROOT / "systemd"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash required")


@pytest.fixture(autouse=True)
def setup(tmp_path):
    # tmp_path-based env + unit dir shared by every test via the helper below.
    yield


def _run(tmp_path, script: str, *, env_text: str | None = None,
         unit_text: str | None = None, extra_env: dict | None = None):
    env_file = tmp_path / "etc" / "readsbstats.env"
    unit_dir = tmp_path / "units"
    unit_dir.mkdir(exist_ok=True)
    if env_text is not None:
        env_file.parent.mkdir(exist_ok=True)
        env_file.write_text(env_text)
    if unit_text is not None:
        (unit_dir / "readsbstats-collector.service").write_text(unit_text)
    env = {
        "PATH": os.environ["PATH"],
        "RSBS_ENV_FILE": str(env_file),
        "UNIT_DEST": str(unit_dir),
    }
    env.update(extra_env or {})
    proc = subprocess.run(
        ["bash", "-c", f"set -euo pipefail; source '{LIB}'; {script}"],
        env=env, capture_output=True, text=True,
    )
    return proc, env_file, unit_dir


def _resolve(tmp_path, **kw):
    proc, env_file, unit_dir = _run(
        tmp_path, 'resolve_data_dir; echo "$DATA_DIR|$DATA_DIR_SOURCE"', **kw)
    return proc, env_file, unit_dir


# ---- env_value ---------------------------------------------------------------

class TestEnvValue:
    def test_last_uncommented_line_wins(self, tmp_path):
        proc, _, _ = _run(tmp_path, "env_value RSBS_X", env_text=(
            "RSBS_X=one\n# RSBS_X=commented\n  RSBS_X=two\nRSBS_Y=other\n"))
        assert proc.stdout == "two\n"

    @pytest.mark.parametrize("raw", ['"/srv/a"', "'/srv/a'", "/srv/a"])
    def test_quotes_stripped(self, tmp_path, raw):
        proc, _, _ = _run(tmp_path, "env_value RSBS_X", env_text=f"RSBS_X={raw}\n")
        assert proc.stdout == "/srv/a\n"

    def test_commented_only_is_empty(self, tmp_path):
        proc, _, _ = _run(tmp_path, "env_value RSBS_X", env_text="# RSBS_X=/srv/a\n")
        assert proc.returncode == 0 and proc.stdout == ""

    def test_missing_file_is_empty_and_ok(self, tmp_path):
        proc, _, _ = _run(tmp_path, "env_value RSBS_X")
        assert proc.returncode == 0 and proc.stdout == ""

    def test_prefix_name_does_not_match(self, tmp_path):
        proc, _, _ = _run(tmp_path, "env_value RSBS_X", env_text="RSBS_XY=nope\n")
        assert proc.stdout == ""

    def test_file_without_trailing_newline(self, tmp_path):
        proc, _, _ = _run(tmp_path, "env_value RSBS_X", env_text="RSBS_X=/srv/a")
        assert proc.stdout == "/srv/a\n"

    def test_file_is_never_sourced(self, tmp_path):
        marker = tmp_path / "pwned"
        proc, _, _ = _run(tmp_path, "env_value RSBS_X",
                          env_text=f"touch {marker}\nRSBS_X=$(touch {marker})\n")
        assert not marker.exists()
        assert proc.returncode == 0


# ---- valid_data_dir ----------------------------------------------------------

class TestValidDataDir:
    @pytest.mark.parametrize("d", [
        "/var/lib/readsbstats", "/mnt/usb-disk/rsbs", "/srv/a.b_c", "/x",
        "/srv/..hidden/data",
    ])
    def test_accepts(self, tmp_path, d):
        proc, _, _ = _run(tmp_path, f"valid_data_dir '{d}'")
        assert proc.returncode == 0, proc.stderr

    @pytest.mark.parametrize("d", [
        "relative/dir", "", "/", "/srv/with space", "/srv/a|b", "/srv/a@b",
        "/srv/../etc", "/..", "/srv/..", "/srv/a;b", "/srv/$HOME",
    ])
    def test_rejects(self, tmp_path, d):
        proc, _, _ = _run(tmp_path, f"valid_data_dir '{d}'")
        assert proc.returncode != 0

    def test_rejects_newline_injection(self, tmp_path):
        proc, _, _ = _run(
            tmp_path, r"valid_data_dir $'/srv/a\nExecStartPre=/bin/evil'")
        assert proc.returncode != 0


# ---- resolve_data_dir --------------------------------------------------------

class TestResolveDataDir:
    def test_env_file_wins_over_installed_unit(self, tmp_path):
        proc, env_file, _ = _resolve(
            tmp_path, env_text='RSBS_DATA_DIR="/srv/from-env"\n',
            unit_text="[Service]\nReadWritePaths=/srv/old\n")
        assert proc.stdout.strip() == "/srv/from-env|env"
        assert env_file.read_text() == 'RSBS_DATA_DIR="/srv/from-env"\n'  # untouched

    def test_default_when_nothing(self, tmp_path):
        proc, env_file, _ = _resolve(tmp_path)
        assert proc.stdout.strip() == "/var/lib/readsbstats|default"
        assert not env_file.exists()

    def test_default_ignores_templated_unit(self, tmp_path):
        proc, env_file, _ = _resolve(
            tmp_path, unit_text="[Service]\nReadWritePaths=@DATA_DIR@\n")
        assert proc.stdout.strip() == "/var/lib/readsbstats|default"
        assert not env_file.exists()

    def test_migration_from_installed_unit_persists_once(self, tmp_path):
        unit = "[Service]\nReadWritePaths=/srv/x\nReadOnlyPaths=/run/readsb\n"
        proc, env_file, _ = _resolve(tmp_path, env_text="RSBS_LAT=1.0\n",
                                     unit_text=unit)
        assert proc.stdout.strip() == "/srv/x|migrated"
        text = env_file.read_text()
        assert text == (
            "RSBS_LAT=1.0\n"
            "# Added by update.sh (v2.32.0): data directory migrated from the installed units.\n"
            "RSBS_DATA_DIR=/srv/x\n")
        # Second call: now sourced from the env file, nothing appended.
        proc2, _, _ = _resolve(tmp_path)
        assert proc2.stdout.strip() == "/srv/x|env"
        assert env_file.read_text() == text

    def test_migration_creates_missing_env_file_mode_600(self, tmp_path):
        proc, env_file, _ = _resolve(
            tmp_path, unit_text="[Service]\nReadWritePaths=/srv/x\n")
        assert proc.stdout.strip() == "/srv/x|migrated"
        assert (env_file.stat().st_mode & 0o777) == 0o600
        assert env_file.read_text().count("RSBS_DATA_DIR=") == 1

    def test_migration_appends_on_new_line_when_no_trailing_newline(self, tmp_path):
        proc, env_file, _ = _resolve(
            tmp_path, env_text="RSBS_LAT=1.0",
            unit_text="[Service]\nReadWritePaths=/srv/x\n")
        lines = env_file.read_text().splitlines()
        assert lines[0] == "RSBS_LAT=1.0"
        assert lines[-1] == "RSBS_DATA_DIR=/srv/x"

    def test_invalid_env_value_fails(self, tmp_path):
        proc, _, _ = _resolve(tmp_path, env_text="RSBS_DATA_DIR=relative/dir\n")
        assert proc.returncode != 0
        assert "ERROR" in proc.stderr

    def test_invalid_installed_unit_path_fails_without_persisting(self, tmp_path):
        proc, env_file, _ = _resolve(
            tmp_path, unit_text="[Service]\nReadWritePaths=/srv/a b\n")
        # whitespace in the unit value => treated as unusable, falls to default
        assert proc.stdout.strip() == "/var/lib/readsbstats|default"
        assert not env_file.exists()

    def test_parent_traversal_in_unit_path_rejected(self, tmp_path):
        proc, env_file, _ = _resolve(
            tmp_path, unit_text="[Service]\nReadWritePaths=/srv/../etc\n")
        assert proc.returncode != 0
        assert not env_file.exists()


# ---- render_units ------------------------------------------------------------

class TestRenderUnits:
    def test_renders_every_unit_without_placeholder(self, tmp_path):
        proc, _, unit_dir = _run(
            tmp_path, f"render_units /srv/rsbs '{SYSTEMD}'")
        assert proc.returncode == 0, proc.stderr
        sources = sorted(p.name for p in SYSTEMD.iterdir()
                         if p.suffix in (".service", ".timer"))
        assert sources, "no units found"
        assert sorted(p.name for p in unit_dir.iterdir()) == sources
        for name in sources:
            text = (unit_dir / name).read_text()
            assert "@DATA_DIR@" not in text, name
        for name in ("collector", "web", "vdl2", "updater", "dbcheck", "dbcheck-full"):
            text = (unit_dir / f"readsbstats-{name}.service").read_text()
            assert "ReadWritePaths=/srv/rsbs" in text
            assert "RequiresMountsFor=/srv/rsbs" in text
            assert "Environment=RSBS_DATA_DIR=/srv/rsbs" in text
        mcp = (unit_dir / "readsbstats-mcp.service").read_text()
        assert "InaccessiblePaths=-/srv/rsbs" in mcp
        # readsb's runtime dir vanishes while readsb is down: optional (`-`).
        collector = (unit_dir / "readsbstats-collector.service").read_text()
        assert "ReadOnlyPaths=-/run/readsb" in collector.splitlines()

    def test_default_dir_render_only_changes_placeholder_lines(self, tmp_path):
        proc, _, unit_dir = _run(
            tmp_path, f"render_units /var/lib/readsbstats '{SYSTEMD}'")
        assert proc.returncode == 0, proc.stderr
        for src in SYSTEMD.glob("*.service"):
            expect = src.read_text().replace("@DATA_DIR@", "/var/lib/readsbstats")
            assert (unit_dir / src.name).read_text() == expect

    def test_no_temp_files_left_behind(self, tmp_path):
        _, _, unit_dir = _run(tmp_path, f"render_units /srv/rsbs '{SYSTEMD}'")
        assert not [p for p in unit_dir.iterdir() if p.name.startswith(".")]

    @pytest.mark.parametrize("bad", ["rel", "/a b", "/a/../b", ""])
    def test_refuses_invalid_dir(self, tmp_path, bad):
        proc, _, unit_dir = _run(tmp_path, f"render_units '{bad}' '{SYSTEMD}'")
        assert proc.returncode != 0
        assert not list(unit_dir.iterdir())

    def test_fails_if_placeholder_survives(self, tmp_path):
        src = tmp_path / "src"
        src.mkdir()
        # Simulate a substitution that silently does nothing (sed stubbed to cat).
        (src / "x.service").write_text("[Service]\nReadWritePaths=@DATA_DIR@\n")
        proc, _, unit_dir = _run(
            tmp_path, f"sed() {{ cat \"$2\"; }}; render_units /srv/rsbs '{src}'")
        assert proc.returncode != 0
        assert "still contains" in proc.stderr
        assert not (unit_dir / "x.service").exists()


# ---- text-level invariants of the scripts ------------------------------------

class TestScriptsWiring:
    def test_lib_is_shellcheck_annotated_and_has_no_sed_inplace(self):
        text = LIB.read_text()
        assert text.startswith("# shellcheck shell=bash")
        assert not re.search(r"\bsed\s+-i", text)

    @pytest.mark.parametrize("script", ["install.sh", "update.sh"])
    def test_scripts_source_lib_and_render_units(self, script):
        sh = (ROOT / "scripts" / script).read_text()
        assert "_deploy_lib.sh" in sh
        assert 'render_units "$DATA_DIR" "$APP_DIR/systemd"' in sh
        assert not re.search(r'^\s*cp "\$APP_DIR/systemd/[^"]*\.(service|timer)"', sh, re.M)
        assert "/mnt/" + "ext" not in sh


    @pytest.mark.parametrize("script", ["install.sh", "update.sh"])
    def test_scripts_grant_nginx_group(self, script):
        # A fresh install chmods /opt/readsbstats to o= — without the nginx
        # group step nginx 403s on frontend/dist until the first update.sh.
        sh = (ROOT / "scripts" / script).read_text()
        assert re.search(r'^\s*ensure_nginx_group "\$SERVICE_USER"', sh, re.M)
        assert "NGINX_USER" not in sh  # the loop lives in the lib only


class TestEnsureNginxGroup:
    def test_adds_missing_users_and_restarts_once(self, tmp_path):
        bindir = tmp_path / "bin"
        bindir.mkdir()
        log = tmp_path / "calls.log"
        stubs = {
            "getent": "exit 0",
            "id": 'case "$1" in -u) [[ "$2" == www-data ]];; -nG) echo "$2";; esac',
            "usermod": f'echo "usermod $*" >> "{log}"',
            "systemctl": f'echo "systemctl $*" >> "{log}"',
        }
        for name, body in stubs.items():
            f = bindir / name
            f.write_text(f"#!/bin/bash\n{body}\n")
            f.chmod(0o755)
        proc, _, _ = _run(tmp_path, "ensure_nginx_group readsbstats",
                          extra_env={"PATH": f"{bindir}:{os.environ['PATH']}"})
        assert proc.returncode == 0, proc.stderr
        assert log.read_text().splitlines() == [
            "usermod -aG readsbstats www-data",
            "systemctl restart nginx",
        ]


# ---- keep_backups_value / prune_backups --------------------------------------

def _mk_backups(tmp_path, stamps, db="history.db"):
    d = tmp_path / "data"
    d.mkdir(exist_ok=True)
    for s in stamps:
        (d / f"{db}.backup.{s}").write_text("x")
    return d


def _left(d, db="history.db"):
    return sorted(p.name[len(db) + len(".backup."):] for p in d.glob(f"{db}.backup.*"))


STAMPS = ["20260101_000001", "20260102_000001", "20260103_000001",
          "20260104_000001", "20260105_000001"]


class TestKeepBackupsValue:
    def test_default_is_three(self, tmp_path):
        proc, _, _ = _run(tmp_path, "keep_backups_value", env_text="RSBS_X=1\n")
        assert proc.stdout == "3\n" and proc.stderr == ""

    @pytest.mark.parametrize("v", ["1", "5", "20"])
    def test_valid(self, tmp_path, v):
        proc, _, _ = _run(tmp_path, "keep_backups_value",
                          env_text=f"RSBS_KEEP_BACKUPS={v}\n")
        assert proc.stdout == f"{v}\n" and proc.stderr == ""

    @pytest.mark.parametrize("v", ["0", "-1", "abc", "2.5", "03", "99999999999999999999"])
    def test_invalid_falls_back_with_warning(self, tmp_path, v):
        proc, _, _ = _run(tmp_path, "keep_backups_value",
                          env_text=f"RSBS_KEEP_BACKUPS={v}\n")
        assert proc.returncode == 0
        assert proc.stdout == "3\n"
        assert "WARNING" in proc.stderr and "RSBS_KEEP_BACKUPS" in proc.stderr

    def test_empty_value_is_default(self, tmp_path):
        # `RSBS_KEEP_BACKUPS=` reads the same as unset (env_value prints nothing).
        proc, _, _ = _run(tmp_path, "keep_backups_value", env_text="RSBS_KEEP_BACKUPS=\n")
        assert proc.returncode == 0 and proc.stdout == "3\n"


class TestPruneBackups:
    def test_keeps_n_newest_by_timestamp(self, tmp_path):
        d = _mk_backups(tmp_path, STAMPS)
        proc, _, _ = _run(tmp_path, f"prune_backups '{d}/history.db' 2")
        assert proc.returncode == 0, proc.stderr
        assert _left(d) == STAMPS[-2:]

    def test_order_follows_name_not_mtime(self, tmp_path):
        d = _mk_backups(tmp_path, STAMPS)
        # Give the oldest-named backup the newest mtime: it must still go.
        os.utime(d / f"history.db.backup.{STAMPS[0]}", (4_000_000_000, 4_000_000_000))
        _run(tmp_path, f"prune_backups '{d}/history.db' 3")
        assert _left(d) == STAMPS[-3:]

    def test_fewer_than_keep_deletes_nothing(self, tmp_path):
        d = _mk_backups(tmp_path, STAMPS[:2])
        proc, _, _ = _run(tmp_path, f"prune_backups '{d}/history.db' 3")
        assert proc.returncode == 0 and _left(d) == STAMPS[:2]

    def test_no_backups_is_ok(self, tmp_path):
        d = tmp_path / "data"
        d.mkdir()
        proc, _, _ = _run(tmp_path, f"prune_backups '{d}/history.db' 3")
        assert proc.returncode == 0

    def test_other_files_untouched(self, tmp_path):
        d = _mk_backups(tmp_path, STAMPS)
        _mk_backups(tmp_path, STAMPS, db="vdl2.db")
        for name in ("history.db", "history.db.backup.pre-v6", "history.db.backup.",
                     "history.db.backup.20260101_000001.bak", "history.db-wal"):
            (d / name).write_text("keep")
        proc, _, _ = _run(tmp_path, f"prune_backups '{d}/history.db' 1")
        assert proc.returncode == 0, proc.stderr
        assert set(_left(d)) == {STAMPS[-1], "20260101_000001.bak", "pre-v6", ""}
        assert _left(d, "vdl2.db") == STAMPS
        for name in ("history.db", "history.db-wal"):
            assert (d / name).exists()

    @pytest.mark.parametrize("keep", ["0", "-1", "abc", ""])
    def test_refuses_invalid_keep(self, tmp_path, keep):
        d = _mk_backups(tmp_path, STAMPS)
        proc, _, _ = _run(tmp_path, f"prune_backups '{d}/history.db' '{keep}'")
        assert proc.returncode != 0
        assert _left(d) == STAMPS


def test_update_uses_keep_backups_helpers():
    text = (ROOT / "scripts" / "update.sh").read_text()
    assert 'KEEP_BACKUPS="$(keep_backups_value)"' in text
    assert "-printf" not in text
    backup = text.index('backup_database "$DB_FILE" || exit 1')
    # Pruning only ever follows a completed backup, and both precede the sync.
    assert backup < text.index('prune_backups "$DB_FILE" "$KEEP_BACKUPS"')
    assert backup < text.index("rsync -a --delete")
    assert "VACUUM INTO" not in text, "back up only through backup_database"


# ---- backup_database (A2612-71) ------------------------------------------------

def _mk_db(tmp_path, rows=1):
    import sqlite3
    d = tmp_path / "data"
    d.mkdir(exist_ok=True)
    conn = sqlite3.connect(d / "history.db")
    conn.execute("CREATE TABLE t (x)")
    conn.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(rows)])
    conn.commit()
    conn.close()
    return d


def _shim(tmp_path, name: str, body: str) -> dict:
    """Put a fake `name` first on PATH; returns the extra env."""
    b = tmp_path / "bin"
    b.mkdir(exist_ok=True)
    f = b / name
    f.write_text("#!/usr/bin/env bash\n" + body)
    f.chmod(0o755)
    return {"PATH": f"{b}:{os.environ['PATH']}"}


# Shell line for a fake sqlite3: $out = the target of "VACUUM INTO '<target>'".
_OUT_FROM_SQL = '''out="$(printf '%s' "${@: -1}" | cut -d"'" -f2)"\n'''


def _fake_df(tmp_path, avail_kb: int) -> dict:
    return _shim(tmp_path, "df", (
        "echo 'Filesystem 1024-blocks Used Available Capacity Mounted'\n"
        f"echo '/dev/sda1 1000 1 {avail_kb} 98% /mnt'\n"))


@pytest.mark.skipif(shutil.which("sqlite3") is None, reason="sqlite3 CLI required")
class TestBackupDatabase:
    def test_writes_a_complete_backup_with_a_prunable_name(self, tmp_path):
        import sqlite3
        d = _mk_db(tmp_path, rows=5)
        proc, _, _ = _run(tmp_path, f"backup_database '{d}/history.db'")
        assert proc.returncode == 0, proc.stderr
        left = _left(d)
        assert len(left) == 1 and re.fullmatch(r"\d{8}_\d{6}", left[0]), left
        conn = sqlite3.connect(d / f"history.db.backup.{left[0]}")
        assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 5
        conn.close()

    def test_failed_vacuum_leaves_nothing_behind_and_fails(self, tmp_path):
        d = _mk_db(tmp_path)
        # Like a full disk: a partial output file and a journal, then an error.
        env = _shim(tmp_path, "sqlite3", (
            _OUT_FROM_SQL +
            'echo partial > "$out"; echo j > "$out-journal"\nexit 1\n'))
        proc, _, _ = _run(tmp_path, f"backup_database '{d}/history.db' || exit 1",
                          extra_env=env)
        assert proc.returncode == 1
        assert "backup" in proc.stderr.lower()
        assert _left(d) == []

    def test_partial_file_never_has_a_final_name(self, tmp_path):
        """While the copy is being written its name must not match the pattern
        prune_backups counts, or a crash would push out a good backup."""
        d = _mk_db(tmp_path)
        env = _shim(tmp_path, "sqlite3", (
            _OUT_FROM_SQL +
            f'echo partial > "$out"; echo "$out" > {tmp_path}/seen\n'))
        proc, _, _ = _run(tmp_path, f"backup_database '{d}/history.db'", extra_env=env)
        assert proc.returncode == 0, proc.stderr
        seen = (tmp_path / "seen").read_text().strip()
        assert re.search(r"\.backup\.\d{8}_\d{6}\.tmp$", seen), seen

    def test_interrupted_script_removes_the_partial_file(self, tmp_path):
        """The script dies in the middle of the copy (SIGTERM, lost session):
        the EXIT trap clears the partial file."""
        d = _mk_db(tmp_path)
        env = _shim(tmp_path, "sqlite3", (
            _OUT_FROM_SQL +
            'echo partial > "$out"\nkill -TERM "$PPID"\nsleep 0.2\n'))
        proc, _, _ = _run(tmp_path, f"backup_database '{d}/history.db'; echo survived",
                          extra_env=env)
        assert proc.returncode != 0
        assert "survived" not in proc.stdout
        assert _left(d) == []

    def test_clears_stale_partials_but_no_other_file(self, tmp_path):
        d = _mk_db(tmp_path)
        _mk_backups(tmp_path, ["20260101_000001.tmp", "20260101_000001.tmp-journal",
                               "20260102_000001", "pre-v6", "mine.tmp"])
        proc, _, _ = _run(tmp_path, f"backup_database '{d}/history.db'")
        assert proc.returncode == 0, proc.stderr
        left = _left(d)
        assert "20260101_000001.tmp" not in left
        assert "20260101_000001.tmp-journal" not in left
        assert {"20260102_000001", "pre-v6", "mine.tmp"} <= set(left)
        assert len(left) == 4

    def test_refuses_without_free_space_for_db_wal_and_margin(self, tmp_path):
        d = _mk_db(tmp_path)
        (d / "history.db").write_bytes(b"x" * 3 * 1024 * 1024)
        (d / "history.db-wal").write_bytes(b"x" * 2 * 1024 * 1024)
        # needs 3 MB + 2 MB + 1 MB margin = 6144 kB
        env = _fake_df(tmp_path, 6143) | {"BACKUP_MARGIN_KB": "1024"}
        marker = tmp_path / "ran"
        _shim(tmp_path, "sqlite3", f"touch {marker}\n")
        proc, _, _ = _run(tmp_path, f"backup_database '{d}/history.db' || exit 1",
                          extra_env=env)
        assert proc.returncode == 1
        assert "free space" in proc.stderr
        assert not marker.exists() and _left(d) == []

    def test_accepts_exactly_enough_free_space(self, tmp_path):
        d = _mk_db(tmp_path)
        size_kb = -(-(d / "history.db").stat().st_size // 1024)
        env = _fake_df(tmp_path, size_kb + 1024) | {"BACKUP_MARGIN_KB": "1024"}
        proc, _, _ = _run(tmp_path, f"backup_database '{d}/history.db'", extra_env=env)
        assert proc.returncode == 0, proc.stderr
        assert len(_left(d)) == 1

    def test_unreadable_free_space_refuses(self, tmp_path):
        d = _mk_db(tmp_path)
        env = _shim(tmp_path, "df", "exit 1\n")
        proc, _, _ = _run(tmp_path, f"backup_database '{d}/history.db' || exit 1",
                          extra_env=env)
        assert proc.returncode == 1
        assert "free space" in proc.stderr
        assert _left(d) == []


# ---- wait_for_web_health -------------------------------------------------------

def _fake_curl(tmp_path, responses: list[str]) -> Path:
    """A `curl` that answers call N with responses[N] (the last one repeats).
    "FAIL" exits 7 (connection refused) with no body."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (tmp_path / "responses").write_text("\n".join(responses) + "\n")
    (tmp_path / "calls").write_text("0")
    curl = bindir / "curl"
    curl.write_text(f"""#!/usr/bin/env bash
n=$(cat '{tmp_path}/calls'); echo $((n + 1)) > '{tmp_path}/calls'
echo "$@" >> '{tmp_path}/args'
total=$(wc -l < '{tmp_path}/responses')
idx=$(( n + 1 > total ? total : n + 1 ))
line=$(sed -n "${{idx}}p" '{tmp_path}/responses')
if [[ "$line" == FAIL ]]; then exit 7; fi
printf '%s' "$line"
""")
    curl.chmod(0o755)
    return bindir


def _wait(tmp_path, responses, tries=3):
    bindir = _fake_curl(tmp_path, responses)
    return _run(tmp_path, "wait_for_web_health", extra_env={
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "HEALTH_TRIES": str(tries), "HEALTH_INTERVAL": "0",
    })[0]


class TestWaitForWebHealth:
    def test_ok_on_first_answer(self, tmp_path):
        proc = _wait(tmp_path, ['{"status":"ok","vdl2":null}'])
        assert proc.returncode == 0, proc.stderr
        assert (tmp_path / "calls").read_text().strip() == "1"
        args = (tmp_path / "args").read_text()
        assert "http://127.0.0.1:8080/api/health" in args

    def test_retries_until_the_server_answers(self, tmp_path):
        proc = _wait(tmp_path, ["FAIL", "FAIL", '{"status":"ok"}'], tries=5)
        assert proc.returncode == 0, proc.stderr
        assert (tmp_path / "calls").read_text().strip() == "3"

    def test_fails_when_it_never_answers(self, tmp_path):
        proc = _wait(tmp_path, ["FAIL"], tries=3)
        assert proc.returncode == 1
        assert (tmp_path / "calls").read_text().strip() == "3"
        assert "journalctl -u readsbstats-web" in proc.stderr

    def test_degraded_is_not_healthy(self, tmp_path):
        """/api/health answers 200 with status "degraded" when the DB is
        unreachable: the web process is up but the deploy is not fine."""
        proc = _wait(tmp_path, ['{"status":"degraded","vdl2":null}'], tries=2)
        assert proc.returncode == 1
        assert "degraded" in proc.stderr

    def test_without_curl_it_warns_and_passes(self, tmp_path):
        """The check is a safety net, not a dependency: a host without curl
        gets a warning instead of a failed deploy."""
        bindir = tmp_path / "bin"
        bindir.mkdir()
        for tool in ("bash", "sleep", "cat"):
            src = shutil.which(tool)
            if src:
                (bindir / tool).symlink_to(src)
        proc = _run(tmp_path, "wait_for_web_health",
                    extra_env={"PATH": str(bindir), "HEALTH_INTERVAL": "0"})[0]
        assert proc.returncode == 0, proc.stderr
        assert "WARNING" in proc.stderr and "curl" in proc.stderr


# ---- fetch_wheels / install_python_deps (A2612-70, A2612-72) --------------------

_PY_STUB = r"""#!/usr/bin/env bash
# Test double for venv/bin/python: logs the call, fails when FAIL_ON matches.
echo "$*" >> "$STUB_DIR/calls"
if [[ -n "${FAIL_ON:-}" && "$*" == *"$FAIL_ON"* ]]; then echo "stub: failed" >&2; exit 1; fi
prev=""
for a in "$@"; do
  if [[ "$prev" == "-d" ]]; then echo wheel > "$a/x.whl"; echo "$a" > "$STUB_DIR/dir"; fi
  if [[ "$prev" == "--find-links" ]]; then ls "$a" > "$STUB_DIR/seen"; fi
  prev="$a"
done
"""


class TestPythonDeps:
    def _venv(self, tmp_path):
        bindir = tmp_path / "app" / "venv" / "bin"
        bindir.mkdir(parents=True)
        (bindir / "python").write_text(_PY_STUB)
        (bindir / "python").chmod(0o755)
        (tmp_path / "wheels").mkdir()
        return {"STUB_DIR": str(tmp_path), "TMPDIR": str(tmp_path / "wheels")}

    def _calls(self, tmp_path):
        f = tmp_path / "calls"
        return f.read_text().splitlines() if f.exists() else []

    def _both(self, tmp_path):
        return (f"fetch_wheels '{tmp_path}/app/venv' /src || exit 1; echo fetched; "
                f"install_python_deps '{tmp_path}/app' || exit 1; echo installed")

    def test_downloads_both_locks_as_hashed_wheels(self, tmp_path):
        env = self._venv(tmp_path)
        proc, _, _ = _run(tmp_path, self._both(tmp_path), extra_env=env)
        assert proc.returncode == 0, proc.stderr
        download = self._calls(tmp_path)[0]
        assert download.startswith("-I -m pip download ")
        for part in ("--require-hashes", "--only-binary=:all:",
                     "-r /src/requirements-build.lock", "-r /src/requirements.lock"):
            assert part in download

    def test_a_module_in_the_current_directory_is_not_run(self, tmp_path):
        """`python -m pip` alone runs ./pip/ of the directory that root happens
        to be in, for example one planted in /tmp."""
        env = self._venv(tmp_path)
        python = tmp_path / "app" / "venv" / "bin" / "python"
        python.write_text(f"#!/usr/bin/env bash\nexec '{sys.executable}' \"$@\"\n")
        for name in ("pip", "ssl"):
            (tmp_path / f"{name}.py").write_text(f"open('{tmp_path}/planted', 'w')\n")
        _run(tmp_path, f"cd '{tmp_path}'; {self._both(tmp_path)}", extra_env=env)
        _run(tmp_path, f"cd '{tmp_path}'; WHEEL_DIR=/none install_python_deps '{tmp_path}/app'",
             extra_env=env)
        assert not (tmp_path / "planted").exists()

    def test_installs_offline_from_the_downloaded_wheels(self, tmp_path):
        env = self._venv(tmp_path)
        proc, _, _ = _run(tmp_path, self._both(tmp_path), extra_env=env)
        assert proc.returncode == 0, proc.stderr
        build, deps, package, check = self._calls(tmp_path)[1:]
        wheels = (tmp_path / "dir").read_text().strip()
        for call in (build, deps, package):
            assert call.startswith("-I -m pip install ")
            assert "--no-index" in call, "an install must never reach the network"
            assert f"--find-links {wheels}" in call
        assert (tmp_path / "seen").read_text().strip() == "x.whl"
        for call, lock in ((build, "requirements-build.lock"), (deps, "requirements.lock")):
            assert "--require-hashes" in call
            assert call.endswith(f"-r {tmp_path}/app/{lock}")
        # Nothing unpinned runs as root: the package is built with the locked
        # setuptools that the first step installed.
        assert "--no-build-isolation" in package and "--no-deps" in package
        assert package.endswith(f"-e {tmp_path}/app")
        assert check == "-I -m pip check"

    def test_a_failed_download_stops_with_nothing_changed(self, tmp_path):
        env = self._venv(tmp_path)
        proc, _, _ = _run(tmp_path, self._both(tmp_path),
                          extra_env={**env, "FAIL_ON": "pip download"})
        assert proc.returncode == 1
        assert "fetched" not in proc.stdout
        assert "nothing was changed" in proc.stderr.lower()
        assert len(self._calls(tmp_path)) == 1

    @pytest.mark.parametrize("step", ["app/requirements-build.lock", "app/requirements.lock",
                                      "--no-build-isolation", "pip check"])
    def test_any_failed_install_step_is_an_error(self, tmp_path, step):
        env = self._venv(tmp_path)
        proc, _, _ = _run(tmp_path, self._both(tmp_path), extra_env={**env, "FAIL_ON": step})
        assert proc.returncode == 1
        assert "installed" not in proc.stdout
        assert step in self._calls(tmp_path)[-1]
        assert "services were not restarted" in proc.stderr

    @pytest.mark.parametrize("fail", ["", "pip download", "pip check"])
    def test_the_wheels_are_always_removed(self, tmp_path, fail):
        env = self._venv(tmp_path)
        _run(tmp_path, self._both(tmp_path), extra_env={**env, "FAIL_ON": fail})
        assert list((tmp_path / "wheels").iterdir()) == []

    def test_cleanup_covers_the_wheels_and_a_partial_backup(self, tmp_path):
        """Both need an EXIT trap, and bash keeps only the last one set."""
        env = self._venv(tmp_path)
        d = tmp_path / "data"
        d.mkdir()
        (d / "history.db").write_bytes(b"x")
        bindir = tmp_path / "bin"
        bindir.mkdir()
        (bindir / "sqlite3").write_text(
            "#!/usr/bin/env bash\n" + _OUT_FROM_SQL
            + f'echo part > "$out" && touch "{tmp_path}/wrote"; exit 1\n')
        (bindir / "sqlite3").chmod(0o755)
        env = {**env, "PATH": f"{bindir}:{os.environ['PATH']}", "BACKUP_MARGIN_KB": "0"}
        proc, _, _ = _run(
            tmp_path, f"fetch_wheels '{tmp_path}/app/venv' /src || exit 1; "
                      f"backup_database '{d}/history.db' || exit 1", extra_env=env)
        assert proc.returncode == 1
        assert "backup failed" in proc.stderr
        assert (tmp_path / "wrote").exists()        # there was a partial file
        assert [p.name for p in d.iterdir()] == ["history.db"]
        assert list((tmp_path / "wheels").iterdir()) == []


def test_update_downloads_before_it_changes_anything():
    text = (ROOT / "scripts" / "update.sh").read_text()
    fetch = text.index('\nfetch_wheels "$APP_DIR/venv" "$SRC_DIR" || exit 1\n')
    for marker in ("backup_database", "prune_backups", "rsync -a --delete", "systemctl stop"):
        assert fetch < text.index(marker), marker
    assert text.index("rsync -a --delete") < text.index('\ninstall_python_deps "$APP_DIR" || exit 1\n')


def test_install_downloads_before_it_copies_code():
    text = (ROOT / "scripts" / "install.sh").read_text()
    venv = text.index('$PYTHON -I -m venv "$APP_DIR/venv"')
    fetch = text.index('\nfetch_wheels "$APP_DIR/venv" "$SRC_DIR" || exit 1\n')
    copy = text.index("rsync -a --delete")
    assert venv < fetch < copy < text.index('\ninstall_python_deps "$APP_DIR" || exit 1\n')


@pytest.mark.parametrize("name", ["update.sh", "install.sh"])
def test_scripts_install_python_packages_only_through_the_library(name):
    text = (ROOT / "scripts" / name).read_text()
    code = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
    assert not re.search(r"\bpip\b.*\b(install|download)\b", code)
