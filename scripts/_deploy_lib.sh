# shellcheck shell=bash
# Shared helpers for install.sh and update.sh (sourced, never executed).
#
# Covers the data directory (RSBS_DATA_DIR), rendering the systemd units (the
# @DATA_DIR@ placeholder), the database backup and its pruning, the Python
# packages, the frontend build check, the health wait and the data update.
# Written for bash 3.2+ and safe under `set -euo pipefail`. Paths are
# overridable through the environment so tests can run it unprivileged.

RSBS_ENV_FILE="${RSBS_ENV_FILE:-/etc/readsbstats/readsbstats.env}"
UNIT_DEST="${UNIT_DEST:-/etc/systemd/system}"
DEFAULT_DATA_DIR="${DEFAULT_DATA_DIR:-/var/lib/readsbstats}"

# env_value NAME — print the value of the LAST uncommented NAME=... line of
# $RSBS_ENV_FILE (surrounding quotes stripped); nothing if absent. The file is
# operator config plus secrets, so it is parsed, never sourced.
env_value() {
  local name="$1" line value result=""
  [[ -r "$RSBS_ENV_FILE" ]] || return 0
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line#"${line%%[![:space:]]*}"}"
    case "$line" in
      "$name="*)
        value="${line#"$name="}"
        # Trailing whitespace / CR (CRLF-edited file).
        value="${value%"${value##*[![:space:]]}"}"
        case "$value" in
          \"*\") value="${value#\"}"; value="${value%\"}" ;;
          \'*\') value="${value#\'}"; value="${value%\'}" ;;
        esac
        result="$value"
        ;;
    esac
  done < "$RSBS_ENV_FILE"
  if [[ -n "$result" ]]; then printf '%s\n' "$result"; fi
  return 0
}

# valid_data_dir DIR — absolute path of safe characters only, no `..` segment.
# The value is substituted into unit files: a newline, space, `|` or `@` must
# never get through.
valid_data_dir() {
  local dir="${1-}"
  [[ "$dir" =~ ^/[A-Za-z0-9._/-]+$ ]] || return 1
  case "/$dir/" in
    */../*) return 1 ;;
  esac
  return 0
}

# _installed_data_dir — ReadWritePaths= of the already-installed collector
# unit (first such line, single path); nothing if absent or still templated.
_installed_data_dir() {
  local unit="$UNIT_DEST/readsbstats-collector.service" line value=""
  [[ -r "$unit" ]] || return 0
  while IFS= read -r line || [[ -n "$line" ]]; do
    case "$line" in
      ReadWritePaths=*) value="${line#ReadWritePaths=}"; break ;;
    esac
  done < "$unit"
  value="${value%"${value##*[![:space:]]}"}"
  case "$value" in
    *@*|*[[:space:]]*) return 0 ;;
  esac
  if [[ -n "$value" ]]; then printf '%s\n' "$value"; fi
  return 0
}

# _persist_data_dir DIR — append RSBS_DATA_DIR to the env file (created 0600
# if missing; chown root only when running as root).
_persist_data_dir() {
  local dir="$1" created=0
  if [[ ! -e "$RSBS_ENV_FILE" ]]; then
    created=1
    mkdir -p "$(dirname "$RSBS_ENV_FILE")"
    ( umask 077; : > "$RSBS_ENV_FILE" )
  fi
  # Keep the block on its own lines even if the file lacks a final newline.
  # Checked before the append, not inside it (SC2094: same file read+written).
  local lead=""
  if [[ -s "$RSBS_ENV_FILE" && -n "$(tail -c1 "$RSBS_ENV_FILE")" ]]; then lead=$'\n'; fi
  {
    printf '%s' "$lead"
    echo "# Added by update.sh (v2.32.0): data directory migrated from the installed units."
    echo "RSBS_DATA_DIR=$dir"
  } >> "$RSBS_ENV_FILE"
  if [[ $created -eq 1 && ${EUID:-$(id -u)} -eq 0 ]]; then
    chown root:root "$RSBS_ENV_FILE"
  fi
  return 0
}

# resolve_data_dir — sets DATA_DIR and DATA_DIR_SOURCE (env|migrated|default).
#   1. RSBS_DATA_DIR in the env file
#   2. migration: ReadWritePaths= of the installed collector unit (persisted
#      once into the env file, so later deploys take branch 1)
#   3. DEFAULT_DATA_DIR
resolve_data_dir() {
  local dir src
  dir="$(env_value RSBS_DATA_DIR)"
  if [[ -n "$dir" ]]; then
    src="env"
  else
    dir="$(_installed_data_dir)"
    if [[ -n "$dir" ]]; then
      src="migrated"
      if ! valid_data_dir "$dir"; then
        echo "ERROR: data directory '$dir' (from the installed collector unit) is not a plain absolute path" >&2
        return 1
      fi
      _persist_data_dir "$dir"
    else
      dir="$DEFAULT_DATA_DIR"
      src="default"
    fi
  fi
  if ! valid_data_dir "$dir"; then
    echo "ERROR: invalid RSBS_DATA_DIR '$dir': must be an absolute path of [A-Za-z0-9._/-] without '..'" >&2
    return 1
  fi
  # shellcheck disable=SC2034  # read by install.sh / update.sh
  DATA_DIR="$dir"
  # shellcheck disable=SC2034
  DATA_DIR_SOURCE="$src"
  return 0
}

# render_units DATA_DIR SRC_DIR — write every unit of SRC_DIR into $UNIT_DEST
# with @DATA_DIR@ substituted (atomic: temp file in the destination, then mv).
render_units() {
  local data_dir="${1-}" src_dir="${2-}" src name tmp
  if ! valid_data_dir "$data_dir"; then
    echo "ERROR: refusing to render units: invalid data dir '$data_dir'" >&2
    return 1
  fi
  mkdir -p "$UNIT_DEST"
  for src in "$src_dir"/*.service "$src_dir"/*.timer; do
    [[ -f "$src" ]] || continue
    name="$(basename "$src")"
    tmp="$(mktemp "$UNIT_DEST/.${name}.XXXXXX")"
    if ! sed "s|@DATA_DIR@|$data_dir|g" "$src" > "$tmp"; then
      rm -f "$tmp"
      return 1
    fi
    if grep -q '@DATA_DIR@' "$tmp"; then
      echo "ERROR: $name still contains @DATA_DIR@ after rendering" >&2
      rm -f "$tmp"
      return 1
    fi
    chmod 644 "$tmp"
    mv "$tmp" "$UNIT_DEST/$name"
  done
  return 0
}

# keep_backups_value — print how many history.db backups update.sh keeps:
# RSBS_KEEP_BACKUPS from the env file, an integer 1..9999, default 3. Anything
# else (0, negative, text, a leading zero) warns on stderr and yields 3. An
# empty/absent value is the default, silently.
keep_backups_value() {
  local default=3 raw
  raw="$(env_value RSBS_KEEP_BACKUPS)"
  if [[ -z "$raw" ]]; then
    echo "$default"
  elif [[ "$raw" =~ ^[1-9][0-9]{0,3}$ ]]; then
    echo "$raw"
  else
    echo "WARNING: invalid RSBS_KEEP_BACKUPS '$raw' (want an integer >= 1); keeping $default backups" >&2
    echo "$default"
  fi
}

# Free space the backup must leave behind, in kB (1 GB): the live database, its
# WAL and the code sync still need room on the same disk afterwards.
BACKUP_MARGIN_KB="${BACKUP_MARGIN_KB:-1048576}"
BACKUP_TMP=""
WHEEL_DIR=""

# _deploy_cleanup — the one EXIT trap of the deploy (bash keeps only the last
# trap set): remove an unfinished backup and the downloaded wheels, whatever
# ended the script.
_deploy_cleanup() {
  if [[ -n "$BACKUP_TMP" ]]; then rm -f -- "$BACKUP_TMP" "$BACKUP_TMP-journal"; fi
  BACKUP_TMP=""
  if [[ -n "$WHEEL_DIR" ]]; then rm -rf -- "$WHEEL_DIR"; fi
  WHEEL_DIR=""
}

# fetch_wheels VENV SRC_DIR — download every Python package the deploy installs
# (requirements.lock, and the build tools of requirements-build.lock) into a
# private temporary directory, checked against the hashes. Runs BEFORE anything
# is changed: without network, or with a wrong hash, the deploy stops while the
# old code still has its old libraries (A2612-70). Wheels only, so no
# third-party build code runs as root. python -I: without it, `-m pip` runs a
# ./pip/ from the current directory, which may be /tmp.
fetch_wheels() {
  local venv="${1-}" src="${2-}"
  WHEEL_DIR="$(mktemp -d "${TMPDIR:-/tmp}/rsbs-wheels.XXXXXX")" || return 1
  trap _deploy_cleanup EXIT
  echo "==> Downloading Python packages"
  if ! "$venv/bin/python" -I -m pip download -q --disable-pip-version-check \
      --require-hashes --only-binary=:all: -d "$WHEEL_DIR" \
      -r "$src/requirements-build.lock" -r "$src/requirements.lock"; then
    echo "ERROR: could not download the Python packages; nothing was changed" >&2
    return 1
  fi
  return 0
}

# install_python_deps APP_DIR — install what fetch_wheels downloaded, offline:
# the locked pip and setuptools, then the locked libraries, then the package
# itself with --no-deps (it can pull nothing outside the lock) and
# --no-build-isolation (it is built by the locked setuptools; an isolated build
# would download an unpinned one and run it as root, A2612-72).
# --no-warn-conflicts: until the package is installed, the OLD readsbstats
# metadata pins the old versions and would print a spurious "readsbstats
# requires fastapi==<old>" on every bump. `pip check` is the real check.
install_python_deps() {
  local app="${1-}"
  local -a pip=("$app/venv/bin/python" -I -m pip)
  local -a offline=(install -q --no-index --find-links "$WHEEL_DIR")
  if ! "${pip[@]}" "${offline[@]}" --require-hashes -r "$app/requirements-build.lock" \
      || ! "${pip[@]}" "${offline[@]}" --require-hashes --no-warn-conflicts -r "$app/requirements.lock" \
      || ! "${pip[@]}" "${offline[@]}" --no-deps --no-build-isolation -e "$app" \
      || ! "${pip[@]}" check; then
    echo "ERROR: installing the Python packages failed; the services were not restarted." >&2
    echo "       The new code is in place but may miss a library: fix the cause and re-run." >&2
    return 1
  fi
  return 0
}

# _clear_stale_partials DB_FILE — remove DB_FILE.backup.YYYYmmdd_HHMMSS.tmp
# (and its -journal) left by a run that could not clean up (power loss, kill -9).
_clear_stale_partials() {
  local f suffix
  for f in "$1".backup.*; do
    [[ -f "$f" ]] || continue
    suffix="${f##*.backup.}"
    [[ "$suffix" =~ ^[0-9]{8}_[0-9]{6}\.tmp(-journal)?$ ]] || continue
    echo "==> Removing unfinished backup $f"
    rm -f -- "$f"
  done
}

# _file_kb FILE — size in kB rounded up; 0 when it does not exist.
_file_kb() {
  local bytes
  [[ -f "$1" ]] || { echo 0; return 0; }
  bytes="$(wc -c < "$1")" || return 1
  echo $(( (bytes + 1023) / 1024 ))
}

# backup_database DB_FILE — snapshot DB_FILE to DB_FILE.backup.YYYYmmdd_HHMMSS.
# Refuses when the disk cannot hold the database, its WAL and BACKUP_MARGIN_KB.
# The copy is written as <name>.tmp and renamed only once complete, so a file
# with a final name (the only kind prune_backups counts) is always a whole
# backup. Returns 1 with the reason on stderr; call as `… || exit 1`.
backup_database() {
  local db="${1-}" final db_kb wal_kb need_kb free_kb
  _clear_stale_partials "$db" || return 1

  db_kb="$(_file_kb "$db")" || return 1
  wal_kb="$(_file_kb "$db-wal")" || return 1
  need_kb=$(( db_kb + wal_kb + BACKUP_MARGIN_KB ))
  free_kb="$(df -Pk "$(dirname "$db")" 2>/dev/null | awk 'NR == 2 { print $4 }')" || free_kb=""
  if [[ ! "$free_kb" =~ ^[0-9]+$ ]]; then
    echo "ERROR: cannot read the free space of $(dirname "$db"); no backup made" >&2
    return 1
  fi
  if (( free_kb < need_kb )); then
    echo "ERROR: not enough free space for a database backup in $(dirname "$db"):" >&2
    echo "       $(( free_kb / 1024 )) MB free, $(( need_kb / 1024 )) MB needed." >&2
    echo "       Nothing was changed. Free some space (e.g. an old $(basename "$db").backup.*) and re-run." >&2
    return 1
  fi

  final="$db.backup.$(date +%Y%m%d_%H%M%S)"
  echo "==> Backing up database → $final"
  BACKUP_TMP="$final.tmp"
  trap _deploy_cleanup EXIT
  # VACUUM INTO yields a transactionally-consistent snapshot of a live WAL
  # DB. A plain cp races the writer and produces a truncated/corrupt copy
  # (observed on the 2026-06-10 dump). -cmd ".timeout 30000" lets the CLI
  # wait up to 30 s for any in-flight write transaction to finish (the default
  # busy_timeout is 0, which would fail immediately if the collector is writing).
  # sync before the rename: a power cut must not leave a final name on
  # data that never reached the disk.
  if ! sqlite3 -cmd ".timeout 30000" "$db" "VACUUM INTO '$BACKUP_TMP'" \
      || ! sync "$BACKUP_TMP" || ! mv -- "$BACKUP_TMP" "$final"; then
    echo "ERROR: database backup failed; nothing was changed" >&2
    return 1
  fi
  BACKUP_TMP=""
  return 0
}

# prune_backups DB_FILE KEEP — delete all but the KEEP newest
# DB_FILE.backup.YYYYmmdd_HHMMSS files. "Newest" is by name: the timestamp
# suffix sorts lexicographically = chronologically, and (unlike mtime) that
# needs no GNU-only `find -printf`/`stat`. Files with any other suffix
# (e.g. a hand-made .backup.pre-v6) and other databases' backups are never
# touched. The glob expands in sorted order; bash 3.2 safe (no empty-array
# expansion under `set -u`).
prune_backups() {
  local db="${1-}" keep="${2-}" f n=0 i=0
  local -a found=()
  if [[ -z "$db" || ! "$keep" =~ ^[1-9][0-9]{0,3}$ ]]; then
    echo "ERROR: prune_backups needs DB_FILE and an integer KEEP >= 1" >&2
    return 1
  fi
  for f in "$db".backup.*; do
    [[ -f "$f" ]] || continue
    [[ "${f##*.backup.}" =~ ^[0-9]{8}_[0-9]{6}$ ]] || continue
    found[n]="$f"
    n=$((n + 1))
  done
  while (( i < n - keep )); do
    rm -- "${found[i]}"
    i=$((i + 1))
  done
  return 0
}

# ensure_nginx_group SERVICE_USER — let nginx read the o= app tree.
# nginx-readsbstats.conf serves /stats/assets/ and /stats/favicon.svg via
# `alias` instead of proxying to FastAPI (one fewer hop per request). nginx
# runs as www-data on Debian/Ubuntu packages or as `nginx` on upstream
# / RHEL-style packages — some systems even have both users present, so
# loop over both candidates and add whichever exist. Without group
# membership, nginx hits 403 on the chmod -R u=rwX,g=rX,o= tree.
# Idempotent — usermod -aG is a no-op if the user is already a member.
# Group membership applies at process start, so nginx is restarted (not
# reloaded) the FIRST time membership changes; later runs skip silently.
# Called by both install.sh (a fresh install used to 403 until the first
# update.sh) and update.sh.
ensure_nginx_group() {
    local service_user="$1" nginx_user changed=0
    getent group "$service_user" >/dev/null 2>&1 || return 0
    for nginx_user in www-data nginx; do
        if id -u "$nginx_user" >/dev/null 2>&1; then
            if ! id -nG "$nginx_user" | tr ' ' '\n' | grep -qx "$service_user"; then
                echo "==> Adding $nginx_user to $service_user group (one-time, for nginx-direct static)"
                usermod -aG "$service_user" "$nginx_user"
                changed=1
            fi
        fi
    done
    if [[ $changed -eq 1 ]]; then
        echo "==> Restarting nginx so the new group membership takes effect"
        systemctl restart nginx \
            || echo "WARNING: nginx restart failed; run 'systemctl restart nginx' manually" >&2
    fi
    return 0
}

# check_frontend_dist SRC_DIR — refuse to ship a missing or stale SPA build.
# The React SPA is built on the dev machine; the Pi never installs Node, so
# install.sh / update.sh copy frontend/dist as is. Without this check,
# "git pull && bash update.sh" silently ships yesterday's dist whenever the
# developer forgot to rebuild, and an install without any dist serves no UI.
# Compares every build input (src/, public/, index.html, vite.config.ts,
# package.json, tsconfig*.json) and package-lock.json against
# frontend/dist/index.html. A tree with dist but no frontend/src (a shipped
# build without sources) has nothing to compare and passes.
# Returns 1 with the reason on stderr; callers use `check_frontend_dist … || exit 1`
# so the ERR trap does not replace the message with a generic line.
check_frontend_dist() {
  local fe="${1-}/frontend" stale=""
  if [[ ! -f "$fe/dist/index.html" ]]; then
    echo "ERROR: $fe/dist not built — run 'cd frontend && npm ci && npm run build' first" >&2
    return 1
  fi
  [[ -d "$fe/src" ]] || return 0
  # Two finds in sequence, not `{ …; } | head -n 1`: under pipefail the second
  # find dies with SIGPIPE once head exits, the assignment fails and set -e
  # aborts (exit 141) before the "rebuild first" message below is printed.
  stale="$(find "$fe/src" "$fe/public" \
    -newer "$fe/dist/index.html" -print -quit 2>/dev/null || true)"
  if [[ -z "$stale" ]]; then
    stale="$(find "$fe" -maxdepth 1 -type f \
      \( -name index.html -o -name vite.config.ts -o -name package.json \
         -o -name 'tsconfig*.json' \) \
      -newer "$fe/dist/index.html" -print -quit 2>/dev/null || true)"
  fi
  if [[ -n "$stale" ]]; then
    echo "ERROR: ${stale#"${1-}"/} is newer than frontend/dist — rebuild first:" >&2
    echo "       cd frontend && npm run build" >&2
    return 1
  fi
  if [[ -f "$fe/package-lock.json" && "$fe/package-lock.json" -nt "$fe/dist/index.html" ]]; then
    echo "ERROR: frontend/package-lock.json is newer than frontend/dist — reinstall + rebuild:" >&2
    echo "       cd frontend && npm ci && npm run build" >&2
    return 1
  fi
  return 0
}

# wait_for_web_health — poll the web service's /api/health (directly on the
# uvicorn port, bypassing nginx) until it reports "status":"ok". The web unit
# is Type=simple, so `systemctl is-active` right after a restart only says the
# process exists, not that it imports, opens the DB and serves.
# "degraded" (DB unreachable) counts as unhealthy. HEALTH_URL / HEALTH_TRIES /
# HEALTH_INTERVAL override the defaults (tests). Without curl it only warns:
# the check is a safety net, not a dependency. Returns 1 when never healthy.
wait_for_web_health() {
  local url="${HEALTH_URL:-http://127.0.0.1:8080/api/health}"
  local tries="${HEALTH_TRIES:-30}" interval="${HEALTH_INTERVAL:-1}"
  local i=0 body=""
  if ! command -v curl >/dev/null 2>&1; then
    echo "WARNING: curl not found; skipping the web health check ($url)" >&2
    return 0
  fi
  while (( i < tries )); do
    i=$((i + 1))
    body="$(curl -fsS -m 3 "$url" 2>/dev/null || true)"
    if [[ "$body" == *'"status":"ok"'* ]]; then
      echo "==> Web healthy ($url)"
      return 0
    fi
    if (( i < tries )); then sleep "$interval"; fi
  done
  echo "ERROR: web not healthy after $tries attempts ($url): ${body:-no answer}" >&2
  echo "       journalctl -u readsbstats-web -n 50" >&2
  return 1
}

# parse_update_args [ARG] — set MODE for update.sh: none → code, --db-only → db,
# --full → full; -h/--help prints usage and exits 0. Anything else (a typo used
# to fall through to a full code deploy, A2612-26) or more than one argument
# prints usage to stderr and exits 2.
_update_usage() {
  echo "usage: update.sh [--db-only | --full]"
  echo "  (none)     sync code + restart services"
  echo "  --db-only  sync code + update the aircraft/airline database"
  echo "  --full     sync code + restart services + update the database"
}

# shellcheck disable=SC2034  # MODE is read by update.sh
parse_update_args() {
  MODE="code"
  if (( $# > 1 )); then
    _update_usage >&2
    exit 2
  fi
  case "${1:-}" in
    "") ;;
    --db-only) MODE="db" ;;
    --full) MODE="full" ;;
    -h|--help) _update_usage; exit 0 ;;
    *) echo "ERROR: unknown argument: $1" >&2; _update_usage >&2; exit 2 ;;
  esac
}

# run_db_update — the aircraft/airline DB update through readsbstats-updater
# .service, the path the weekly timer and install.sh use: the unit loads
# readsbstats.env and its sandbox, stops the collector (ExecStartPre) and
# starts it again even when the run fails (ExecStopPost). update.sh used to run
# db_updater itself and, under set -e, left the collector stopped when it
# failed (A2612-02). Returns non-zero on a failed or skipped run; the collector
# is always started (blocking) before returning.
run_db_update() {
  local tries="${COLLECTOR_SETTLE_TRIES:-300}" pause="${COLLECTOR_SETTLE_SLEEP:-1}"
  local i=0 rc=0 before after inv joined=""
  # The unit's ExecCondition skips the run while the collector is still
  # activating (e.g. its post-crash quick_check): wait for it to settle.
  while (( i < tries )) && \
        [[ "$(systemctl show -p ActiveState --value readsbstats-collector)" == "activating" ]]; do
    i=$((i + 1))
    sleep "$pause"
  done
  # The weekly timer's run may be at work right now; `systemctl start` then
  # waits for that run instead of starting another.
  if [[ "$(systemctl show -p SubState --value readsbstats-updater)" == "start" ]]; then
    joined=1
    echo "==> The database updater is already running, waiting for it"
  else
    echo "==> Updating aircraft & airline databases (readsbstats-updater.service; stops the collector)"
  fi
  before="$(systemctl show -p ExecMainStartTimestampMonotonic --value readsbstats-updater)"
  systemctl start readsbstats-updater.service || rc=$?
  after="$(systemctl show -p ExecMainStartTimestampMonotonic --value readsbstats-updater)"
  inv="$(systemctl show -p InvocationID --value readsbstats-updater)"
  journalctl -u readsbstats-updater -o cat --no-pager "_SYSTEMD_INVOCATION_ID=$inv" || true
  if (( rc == 0 )) && [[ -z "$joined" ]] && [[ "$after" == "$before" || -z "$after" || "$after" == "0" ]]; then
    # ExecCondition exit 1 means "skip", which systemctl reports as success.
    # ExecStart never ran: the main-process start time is unchanged (or unset,
    # if systemd clears it for the new start job).
    echo "ERROR: the updater run was skipped (collector still starting) — rerun: update.sh --db-only" >&2
    rc=1
  elif (( rc != 0 )); then
    echo "ERROR: database update failed (exit $rc) — see journalctl -u readsbstats-updater" >&2
  fi
  echo "==> Starting collector"
  systemctl start readsbstats-collector.service || rc=$?
  return "$rc"
}
