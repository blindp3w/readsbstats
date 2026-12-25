"""systemd unit files + install.sh — single settings file invariants.

Every service reads its RSBS_* settings from one file,
/etc/readsbstats/readsbstats.env. The documented `tee -a` into it must take
effect on a fresh install, and notify-telegram@ (which requires the file) must
be able to start.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SYSTEMD = ROOT / "systemd"
ENV_FILE = "/etc/readsbstats/readsbstats.env"
OPTIONAL_LINE = f"EnvironmentFile=-{ENV_FILE}"


def _lines(path: Path) -> list[str]:
    return [ln.strip() for ln in path.read_text().splitlines()]


def test_collector_and_web_read_optional_env_file():
    for unit in ("readsbstats-collector.service", "readsbstats-web.service"):
        assert OPTIONAL_LINE in _lines(SYSTEMD / unit), unit


@pytest.mark.parametrize("unit", [
    "readsbstats-updater.service",
    "readsbstats-dbcheck.service",
    "readsbstats-dbcheck-full.service",
])
def test_db_maintenance_units_read_optional_env_file_after_data_dir(unit):
    """A2612-03: these open history.db through config, so the documented
    updater tunables (RSBS_AIRCRAFT_DB_MIN_RATIO, …) and an explicit
    RSBS_DB_PATH were silently ignored. The env file comes after
    Environment=RSBS_DATA_DIR so it wins, as in the collector and web units."""
    lines = _lines(SYSTEMD / unit)
    assert OPTIONAL_LINE in lines, unit
    assert lines.index("Environment=RSBS_DATA_DIR=@DATA_DIR@") < lines.index(OPTIONAL_LINE)


def test_notify_telegram_still_requires_same_file():
    assert f"EnvironmentFile={ENV_FILE}" in _lines(SYSTEMD / "notify-telegram@.service")


def test_web_keeps_vdl2_env_file():
    assert "EnvironmentFile=-/etc/readsbstats/vdl2.env" in _lines(SYSTEMD / "readsbstats-web.service")


def test_vdl2_env_loads_after_settings_file_and_example_says_so():
    # systemd lets the later EnvironmentFile win: vdl2.env (which ships an active
    # RSBS_VDL2_ENABLED=false) overrides readsbstats.env for VDL2 vars, so the
    # settings example must point VDL2 settings at vdl2.env.
    lines = _lines(SYSTEMD / "readsbstats-web.service")
    assert lines.index(OPTIONAL_LINE) < lines.index("EnvironmentFile=-/etc/readsbstats/vdl2.env")
    assert "vdl2.env" in (SYSTEMD / "readsbstats.env.example").read_text()


def test_env_example_exists_and_names_are_real_settings():
    example = SYSTEMD / "readsbstats.env.example"
    assert example.is_file()
    src = (ROOT / "src/readsbstats/config.py").read_text() + (
        ROOT / "src/readsbstats/api/_deps.py").read_text()
    names = set(re.findall(r"\bRSBS_[A-Z0-9_]+\b", example.read_text()))
    assert names, "example lists no settings"
    for name in names:
        assert f'"{name}"' in src, f"{name} is not a setting in config.py/_deps.py"


def test_env_example_has_no_active_secret_values():
    # Shipping the example must not enable anything: every assignment is
    # commented out, and no secret is pre-filled.
    for ln in _lines(SYSTEMD / "readsbstats.env.example"):
        assert not re.match(r"^RSBS_[A-Z0-9_]+=", ln), f"uncommented assignment: {ln}"


def test_mcp_env_example_exists_and_names_are_real_settings():
    example = SYSTEMD / "readsbstats-mcp.env.example"
    assert example.is_file()
    src = (ROOT / "src/readsbstats/config.py").read_text()
    names = set(re.findall(r"\bRSBS_[A-Z0-9_]+\b", example.read_text()))
    assert names, "example lists no settings"
    for name in names:
        assert f'"{name}"' in src, f"{name} is not a setting in config.py"


def test_mcp_env_example_has_no_active_values():
    for ln in _lines(SYSTEMD / "readsbstats-mcp.env.example"):
        assert not re.match(r"^RSBS_[A-Z0-9_]+=", ln), f"uncommented assignment: {ln}"


def test_mcp_settings_live_only_in_the_mcp_example():
    assert "RSBS_MCP_" not in (SYSTEMD / "readsbstats.env.example").read_text()


def test_install_sh_creates_env_file_mode_600():
    sh = (ROOT / "scripts/install.sh").read_text()
    assert "systemd/readsbstats.env.example" in sh
    assert re.search(rf"chmod 600 {re.escape(ENV_FILE)}", sh)
    assert re.search(rf"chown root:root {re.escape(ENV_FILE)}", sh)
    # Guarded: an operator's existing file is never overwritten.
    assert re.search(rf"if \[ ! -f {re.escape(ENV_FILE)} \]", sh)


# ---- readsbstats-mcp.service (opt-in, ADR-0022) ------------------------------
MCP_UNIT = SYSTEMD / "readsbstats-mcp.service"


MCP_ENV = "/etc/readsbstats/mcp.env"


def test_mcp_unit_reads_only_its_own_env_file():
    # The shared readsbstats.env carries the Telegram token and other secrets
    # this process must not get; the MCP unit has its own optional file.
    lines = _lines(MCP_UNIT)
    assert f"EnvironmentFile=-{MCP_ENV}" in lines
    env_lines = [ln for ln in lines if ln.startswith("EnvironmentFile=")]
    assert env_lines == [f"EnvironmentFile=-{MCP_ENV}"]
    assert "readsbstats.env" not in "\n".join(ln for ln in lines if not ln.startswith("#"))


def test_mcp_unit_runs_module_as_its_own_dynamic_user():
    lines = _lines(MCP_UNIT)
    assert "DynamicUser=yes" in lines
    assert "SupplementaryGroups=readsbstats" in lines
    assert not any(ln.startswith(("User=", "Group=")) for ln in lines)
    exec_start = [ln for ln in lines if ln.startswith("ExecStart=")]
    assert len(exec_start) == 1
    assert "-m readsbstats.mcp_server" in exec_start[0]


def test_mcp_unit_gets_tokens_through_a_credential():
    lines = _lines(MCP_UNIT)
    assert "LoadCredential=mcp-tokens:/etc/readsbstats/mcp-tokens" in lines
    assert "Environment=RSBS_MCP_TOKENS_FILE=%d/mcp-tokens" in lines


def test_mcp_unit_cannot_reach_the_database_directory():
    lines = _lines(MCP_UNIT)
    assert not any(ln.startswith("ReadWritePaths") for ln in lines)
    assert "InaccessiblePaths=-@DATA_DIR@" in lines
    # readsbstats.env (Telegram token) is group-readable on some installs and
    # the unit is in that group. systemd itself reads mcp.env and mcp-tokens
    # before it sets up the sandbox.
    assert "InaccessiblePaths=-/etc/readsbstats" in lines
    assert not any(ln.startswith(("RequiresMountsFor", "Environment=RSBS_DATA_DIR"))
                   for ln in lines)


def test_mcp_unit_hardening_and_limits():
    lines = _lines(MCP_UNIT)
    assert "ProtectSystem=strict" in lines
    assert "NoNewPrivileges=yes" in lines
    assert "CPUQuota=25%" in lines
    assert "MemoryMax=256M" in lines


def test_mcp_unit_starts_after_web():
    lines = _lines(MCP_UNIT)
    after = next(ln for ln in lines if ln.startswith("After="))
    assert "readsbstats-web.service" in after.split()
    assert "Wants=readsbstats-web.service" in lines


def test_install_sh_installs_mcp_unit_but_never_enables_it():
    sh = (ROOT / "scripts/install.sh").read_text()
    # Rendered with the whole systemd/ dir (includes readsbstats-mcp.service).
    assert 'render_units "$DATA_DIR" "$APP_DIR/systemd"' in sh
    code = [ln for ln in sh.splitlines() if not ln.strip().startswith("#")]
    assert not any("enable" in ln and "readsbstats-mcp" in ln for ln in code)


# ---- configurable data directory (RSBS_DATA_DIR) -----------------------------
DATA_UNITS = ("collector", "web", "vdl2", "updater", "dbcheck", "dbcheck-full")


def _unit(name: str) -> Path:
    return SYSTEMD / f"readsbstats-{name}.service"


def test_data_units_use_the_data_dir_placeholder():
    for name in DATA_UNITS:
        lines = _lines(_unit(name))
        assert "RequiresMountsFor=@DATA_DIR@" in lines, name
        assert "ReadWritePaths=@DATA_DIR@" in lines, name
        assert "Environment=RSBS_DATA_DIR=@DATA_DIR@" in lines, name


def test_requires_mounts_for_sits_in_the_unit_section():
    for name in DATA_UNITS:
        text = _unit(name).read_text()
        unit_sec = text.split("[Service]")[0]
        assert "RequiresMountsFor=@DATA_DIR@" in unit_sec, name


def test_mcp_unit_has_no_mount_ordering_or_data_env():
    text = MCP_UNIT.read_text()
    assert "RequiresMountsFor" not in text
    assert "RSBS_DATA_DIR" not in text


def test_collector_and_vdl2_resource_limits():
    col = _lines(_unit("collector"))
    assert "CPUQuota=50%" in col and "MemoryMax=1G" in col
    vdl2 = _lines(_unit("vdl2"))
    assert "CPUQuota=50%" in vdl2 and "MemoryMax=768M" in vdl2
    for lines in (col, vdl2):
        assert not any(ln.startswith("MemoryHigh") for ln in lines)
        assert "Nice=10" in lines


def test_no_hardcoded_personal_mount_in_shipped_files():
    needle = "/mnt/" + "ext"
    offenders = []
    for sub in ("systemd", "scripts", "src", "tests"):
        for path in (ROOT / sub).rglob("*"):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            if path.suffix in (".pyc", ".db"):
                continue
            try:
                text = path.read_text()
            except UnicodeDecodeError:
                continue
            if needle in text:
                offenders.append(str(path.relative_to(ROOT)))
    assert not offenders, offenders


def test_env_example_documents_data_dir():
    text = (SYSTEMD / "readsbstats.env.example").read_text()
    assert "# RSBS_DATA_DIR=/var/lib/readsbstats" in text


# ---- updater + dbcheck scheduling (2026-10-28 incident) ----------------------

def test_updater_timer_does_not_fire_on_boot():
    # OnBootSec held the collector down ~3 min after every boot; Persistent=
    # already catches up a missed Monday run.
    lines = _lines(SYSTEMD / "readsbstats-updater.timer")
    assert not any(ln.startswith("OnBootSec=") for ln in lines)
    assert "Persistent=true" in lines


def test_updater_skips_while_collector_is_starting():
    lines = _lines(SYSTEMD / "readsbstats-updater.service")
    cond = [ln for ln in lines if ln.startswith("ExecCondition=")]
    assert len(cond) == 1
    assert "readsbstats-collector.service" in cond[0] and "activating" in cond[0]


def test_updater_not_ordered_after_collector():
    # After= on the collector would deadlock ExecStopPost's `systemctl start
    # readsbstats-collector`: systemd orders the updater's stop job before the
    # collector's start job, and that stop job is waiting on ExecStopPost.
    for ln in _lines(SYSTEMD / "readsbstats-updater.service"):
        if ln.startswith(("After=", "Before=")):
            assert "readsbstats-collector" not in ln, ln


def _timeout_start(unit: str) -> int:
    ln = next(ln for ln in _lines(SYSTEMD / unit) if ln.startswith("TimeoutStartSec="))
    return int(ln.split("=", 1)[1])


def test_dbcheck_timeouts_fit_a_cold_large_db():
    assert _timeout_start("readsbstats-dbcheck.service") >= 1800
    assert _timeout_start("readsbstats-dbcheck-full.service") >= 3600


def test_updater_restarts_collector_without_blocking():
    post = [ln for ln in _lines(SYSTEMD / "readsbstats-updater.service")
            if ln.startswith("ExecStopPost=")]
    assert len(post) == 1
    assert "systemctl --no-block start readsbstats-collector.service" in post[0]


@pytest.mark.parametrize("status, started", [("2", False), ("0", True), ("1", True), ("", True)])
def test_updater_leaves_a_halted_collector_stopped(tmp_path, status, started):
    """Run the unit's real shell line against a stub systemctl."""
    line = next(ln for ln in _lines(SYSTEMD / "readsbstats-updater.service")
                if ln.startswith("ExecStopPost="))
    m = re.fullmatch(r"ExecStopPost=\+/bin/sh -c '([^']+)'", line)
    assert m and "$" not in m[1] and "%" not in m[1]     # systemd would expand these
    (tmp_path / "systemctl").write_text(
        '#!/bin/sh\ncase "$*" in\n'
        f'  "show -p ExecMainStatus readsbstats-collector.service") echo "ExecMainStatus={status}" ;;\n'
        f'  *) echo "$*" >> "{tmp_path}/calls" ;;\nesac\n')
    (tmp_path / "systemctl").chmod(0o755)
    subprocess.run(["/bin/sh", "-c", m[1]], check=True,
                   env={"PATH": f"{tmp_path}:/usr/bin:/bin"})
    calls = tmp_path / "calls"
    assert (calls.read_text() if calls.exists() else "") == (
        "--no-block start readsbstats-collector.service\n" if started else "")


_TIMER_UNIT_DEPS = re.compile(r"^(Requires|Requisite|BindsTo)\s*=")
_TIMER_UNIT_SOFT_DEPS = re.compile(r"^(Wants|Upholds)\s*=\s*(.*)$")


def _timer_unit_violation(lines: list[str]) -> str | None:
    """First line of a timer's [Unit] section that pulls a service in, or None.
    Requires/Requisite/BindsTo are always rejected; Wants/Upholds only when a
    value names a `*.service` (a Wants= on e.g. time-sync.target is fine)."""
    section = None
    for ln in lines:
        if ln.startswith("[") and ln.endswith("]"):
            section = ln
        elif section == "[Unit]":
            if _TIMER_UNIT_DEPS.match(ln):
                return ln
            m = _TIMER_UNIT_SOFT_DEPS.match(ln)
            if m and any(v.endswith(".service") for v in m.group(2).split()):
                return ln
    return None


def test_no_timer_has_requires_in_unit_section():
    # A `Requires=` on a timer's [Unit] makes `systemctl start <timer>` (and
    # `enable --now`, and every boot) start the service immediately. The
    # updater would stop the collector for ~3 min on each boot. `Wants=` /
    # `Upholds=` naming a service pull it in the same way (Upholds even keeps
    # restarting it); only non-service targets (time-sync.target) are allowed.
    timers = sorted(SYSTEMD.glob("*.timer"))
    assert timers, "no timers found"
    for timer in timers:
        bad = _timer_unit_violation(_lines(timer))
        assert bad is None, f"{timer.name}: {bad}"


def test_timer_unit_check_catches_service_pulls():
    unit = ["[Unit]", "Description=x", "{}", "[Timer]", "OnCalendar=daily"]

    def check(line):
        return _timer_unit_violation([ln.replace("{}", line) for ln in unit])

    assert check("Requires=readsbstats-updater.service") is not None
    assert check("BindsTo=readsbstats-updater.service") is not None
    assert check("Wants=readsbstats-updater.service") is not None
    assert check("Wants=time-sync.target readsbstats-updater.service") is not None
    assert check("Upholds=readsbstats-updater.service") is not None
    assert check("Wants=time-sync.target") is None
    # outside [Unit] it is not this check's business
    assert _timer_unit_violation(
        ["[Unit]", "[Timer]", "Wants=a.service"]) is None


# ---- sandbox paths owned by other services (2026-12-14 incident) -------------
# readsb's RuntimeDirectory /run/readsb disappears whenever readsb is stopped.
# A sandbox path that does not exist fails namespace setup (status=226/NAMESPACE),
# so the collector could not (re)start while readsb was down and hit StartLimit.
# Every path the unit does not own must carry systemd's `-` (ignore if missing).
_SANDBOX_PATH_KEYS = ("ReadOnlyPaths", "ReadWritePaths", "InaccessiblePaths",
                      "ExecPaths", "NoExecPaths", "BindPaths", "BindReadOnlyPaths")
_OWN_PATHS = ("@DATA_DIR@",)


def _foreign_required_paths(lines: list[str]) -> list[str]:
    """Sandbox path entries not owned by readsbstats and not `-`-prefixed."""
    bad = []
    for ln in lines:
        key, sep, value = ln.partition("=")
        if not sep or key.strip() not in _SANDBOX_PATH_KEYS:
            continue
        for entry in value.split():
            path = entry.split(":", 1)[0]  # Bind*Paths= take SRC[:DEST[:OPTS]]
            if path.startswith("-"):
                continue
            if path.lstrip("+") in _OWN_PATHS:
                continue
            bad.append(f"{key.strip()}={entry}")
    return bad


def test_sandbox_paths_of_other_services_are_optional():
    units = sorted(SYSTEMD.glob("*.service"))
    assert units, "no units found"
    for unit in units:
        bad = _foreign_required_paths(_lines(unit))
        assert not bad, f"{unit.name}: {bad}"


def test_collector_reads_readsb_runtime_dir_optionally():
    assert "ReadOnlyPaths=-/run/readsb" in _lines(_unit("collector"))


def test_foreign_path_check_catches_required_paths():
    assert _foreign_required_paths(["ReadOnlyPaths=/run/readsb"]) == [
        "ReadOnlyPaths=/run/readsb"]
    assert _foreign_required_paths(["ReadWritePaths=@DATA_DIR@ /run/x"]) == [
        "ReadWritePaths=/run/x"]
    assert _foreign_required_paths(["BindReadOnlyPaths=/run/x:/y"]) == [
        "BindReadOnlyPaths=/run/x:/y"]
    assert _foreign_required_paths(["ReadOnlyPaths=-/run/readsb"]) == []
    assert _foreign_required_paths(["ReadWritePaths=@DATA_DIR@"]) == []
    assert _foreign_required_paths(["# ReadOnlyPaths=/run/readsb"]) == []


@pytest.mark.parametrize("unit", sorted(
    p.name for p in SYSTEMD.glob("*.service") if not p.name.startswith("notify-telegram")))
def test_every_service_reports_its_failure(unit):
    """A2612-77: the web and updater units failed silently."""
    text = (SYSTEMD / unit).read_text()
    unit_section = text.split("[Service]", 1)[0]
    assert "\nOnFailure=notify-telegram@%n.service\n" in unit_section


@pytest.mark.parametrize("name", ["collector", "vdl2"])
def test_a_damaged_database_is_not_checked_again_and_again(name):
    """Exit 2 = the startup integrity check failed. On a large database the check
    outlasts StartLimitIntervalSec, so only this stops the restarts."""
    service = _unit(name).read_text().split("[Service]", 1)[1]
    assert "\nRestart=on-failure\n" in service
    assert "\nRestartPreventExitStatus=2\n" in service
