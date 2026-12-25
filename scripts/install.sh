#!/usr/bin/env bash
# readsbstats — first-time installation script.
# Run as root directly on the Raspberry Pi:
#
#   bash install.sh
#
# Source files are expected in the parent directory of this script
# (i.e. project root, wherever you rsynced from your Mac).

set -euo pipefail
trap 'echo "ERROR: install failed at line $LINENO (exit $?)" >&2' ERR

APP_DIR="/opt/readsbstats"
SRC_DIR="$(cd "$(dirname "$0")/.." && pwd)"
SERVICE_USER="readsbstats"
AIRCRAFT_JSON="/run/readsb/aircraft.json"
PYTHON="python3"

# shellcheck source=/dev/null
source "$SRC_DIR/scripts/_deploy_lib.sh"

echo "=== readsbstats installer ==="
echo "    Source : $SRC_DIR"
echo "    App    : $APP_DIR"
echo ""

# ---- Must be root ------------------------------------------------------------
if [[ $EUID -ne 0 ]]; then
  echo "ERROR: run as root" >&2
  exit 1
fi

# ---- Validate source directory -----------------------------------------------
if [[ ! -f "$SRC_DIR/src/readsbstats/collector.py" || ! -f "$SRC_DIR/src/readsbstats/web.py" ]]; then
  echo "ERROR: $SRC_DIR does not look like the readsbstats source tree" >&2
  echo "       (missing src/readsbstats/collector.py or web.py)" >&2
  exit 1
fi

# ---- Frontend build -----------------------------------------------------------
# The SPA is built on the dev machine (the Pi never installs Node). Without a
# current frontend/dist the install would serve no UI.
check_frontend_dist "$SRC_DIR" || exit 1

# ---- Data directory (RSBS_DATA_DIR; default /var/lib/readsbstats) ----------
# Taken from /etc/readsbstats/readsbstats.env, else migrated from an installed
# unit, else the default. The systemd units are rendered from it below.
resolve_data_dir
echo "    Data   : $DATA_DIR (source: $DATA_DIR_SOURCE)"
echo ""

# ---- Python 3.10+ ------------------------------------------------------------
PY_VERSION=$($PYTHON -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')" 2>/dev/null || echo "0.0")
PY_MAJOR=$(echo "$PY_VERSION" | cut -d. -f1)
PY_MINOR=$(echo "$PY_VERSION" | cut -d. -f2)
if [[ $PY_MAJOR -lt 3 || ($PY_MAJOR -eq 3 && $PY_MINOR -lt 10) ]]; then
  echo "ERROR: Python 3.10+ required (found $PY_VERSION)" >&2
  exit 1
fi
echo "Python $PY_VERSION — OK"

# ---- System user -------------------------------------------------------------
if ! id "$SERVICE_USER" &>/dev/null; then
  useradd --system --no-create-home --shell /usr/sbin/nologin "$SERVICE_USER"
  echo "Created system user: $SERVICE_USER"
else
  echo "User $SERVICE_USER already exists"
fi

# ---- Directories -------------------------------------------------------------
mkdir -p "$APP_DIR" "$DATA_DIR"
chown "$SERVICE_USER:$SERVICE_USER" "$DATA_DIR"
echo "Directories ready"

# ---- Python virtualenv + package download -------------------------------------
# Before the code is copied: on a re-run over a working install, a failed
# download must not leave new code on the old libraries. Hashed, fully pinned
# set (scripts/lock_requirements.sh); the same two steps as update.sh.
if [[ ! -f "$APP_DIR/venv/bin/activate" ]]; then
  echo "Creating Python virtualenv…"
  $PYTHON -I -m venv "$APP_DIR/venv"
fi
fetch_wheels "$APP_DIR/venv" "$SRC_DIR" || exit 1

# ---- Copy application files --------------------------------------------------
rsync -a --delete \
  --exclude='.git' \
  --exclude='__pycache__' \
  --exclude='*.pyc' \
  --exclude='venv' \
  --exclude='docs' \
  --exclude='*.db' \
  --exclude='*.db-wal' \
  --exclude='*.db-shm' \
  "$SRC_DIR/" "$APP_DIR/"
chown -R root:"$SERVICE_USER" "$APP_DIR"
chmod -R u=rwX,g=rX,o= "$APP_DIR"
echo "Application files copied"

# nginx serves frontend/dist/ directly and needs group read on the o= tree.
ensure_nginx_group "$SERVICE_USER"

# ---- Python packages ----------------------------------------------------------
# Offline, from the packages downloaded above.
install_python_deps "$APP_DIR" || exit 1
echo "Python dependencies installed"

# ---- Read access to /run/readsb/ ---------------------------------------------
if getent group readsb &>/dev/null; then
  usermod -aG readsb "$SERVICE_USER"
  echo "Added $SERVICE_USER to group 'readsb'"
elif command -v setfacl &>/dev/null && [[ -e "$AIRCRAFT_JSON" ]]; then
  setfacl -m "u:${SERVICE_USER}:r" "$AIRCRAFT_JSON"
  echo "Set ACL read permission on $AIRCRAFT_JSON"
else
  echo "WARNING: could not grant read access to $AIRCRAFT_JSON"
  echo "         Fix manually after install — see docs/troubleshooting.md"
fi

# ---- Systemd services --------------------------------------------------------
# Units are rendered from $APP_DIR/systemd: @DATA_DIR@ is replaced by the data
# directory resolved above (see scripts/_deploy_lib.sh).
# The opt-in VDL2/ACARS ingest unit is installed so it's available, but NOT
# enabled here. The shared flag lives in /etc/readsbstats/vdl2.env (read by
# web + ingest). To turn the feature on: set RSBS_VDL2_ENABLED=true there,
# restart web, then `systemctl enable --now readsbstats-vdl2.service`. See
# docs/operations.md.
# The opt-in MCP server (LLM access, ADR-0022) is installed, NOT enabled here.
# Create client tokens first (scripts/mcp_token.py writes
# /etc/readsbstats/mcp-tokens, which the unit loads as a credential;
# docs/mcp.md), then `systemctl enable --now readsbstats-mcp`. Optional
# settings go in /etc/readsbstats/mcp.env (copy
# systemd/readsbstats-mcp.env.example); it is deliberately NOT created here and
# the unit does not read readsbstats.env.
render_units "$DATA_DIR" "$APP_DIR/systemd"
mkdir -p /etc/readsbstats
if [ ! -f /etc/readsbstats/vdl2.env ]; then
    cp "$APP_DIR/systemd/readsbstats-vdl2.env.example" /etc/readsbstats/vdl2.env
fi
# Single settings file read by collector, web and notify-telegram@ (the latter
# requires it to exist). Holds the Telegram token => root-only. Never overwrite
# an operator's existing file.
if [ ! -f /etc/readsbstats/readsbstats.env ]; then
    cp "$APP_DIR/systemd/readsbstats.env.example" /etc/readsbstats/readsbstats.env
    chmod 600 /etc/readsbstats/readsbstats.env
    chown root:root /etc/readsbstats/readsbstats.env
fi
systemctl daemon-reload
systemctl enable readsbstats-collector.service readsbstats-web.service
systemctl enable --now readsbstats-updater.timer
systemctl enable --now readsbstats-dbcheck.timer
systemctl enable --now readsbstats-dbcheck-full.timer
echo "Services enabled"

# ---- Initial database download -----------------------------------------------
# Through the updater unit, not a direct db_updater run: the import swaps a
# ~620k-row table in one write transaction and must not run next to a live
# collector ("database is locked"). The unit stops the collector, imports, and
# starts it again (ExecStopPost) — also right on a re-run over a running
# install. Type=oneshot, so this blocks until the import is done.
echo ""
echo "Downloading aircraft & airline databases (~30 s)…"
if systemctl start readsbstats-updater.service; then
  echo "Database downloaded and imported"
else
  echo "WARNING: initial database import failed — see 'journalctl -u readsbstats-updater';"
  echo "         retry with: systemctl start readsbstats-updater.service"
fi

# ---- Start services ------------------------------------------------------------
# The updater's ExecStopPost already started the collector (with --no-block);
# `start` waits for that job or starts it if the import never ran. The web
# service is restarted so a re-run picks up the freshly copied code.
systemctl start readsbstats-collector.service
systemctl restart readsbstats-web.service
wait_for_web_health || exit 1
echo "Services started"

# ---- nginx -------------------------------------------------------------------
echo "nginx proxy config: $APP_DIR/nginx-readsbstats.conf"
if ! grep -qr "readsbstats" /etc/nginx/ 2>/dev/null; then
  echo "Add to your nginx server {} block:"
  echo "  include /opt/readsbstats/nginx-readsbstats.conf;"
fi

# ---- Done --------------------------------------------------------------------
LAN_IP=$(hostname -I | awk '{print $1}')
echo ""
echo "=== Installation complete ==="
echo ""
echo "  Web UI   http://${LAN_IP}/stats/"
echo ""
echo "  Logs     journalctl -u readsbstats-collector -f"
echo "           journalctl -u readsbstats-web -f"
echo ""
echo "  Update   bash ${SRC_DIR}/scripts/update.sh"
