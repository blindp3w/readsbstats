# Development

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install --require-hashes -r requirements.lock   # same set as the Pi
.venv/bin/pip install -r requirements-dev.txt                 # pytest, coverage
.venv/bin/pip install -e .
```

### Dependencies and the lock file

`requirements.txt` (mirrored in `pyproject.toml`) holds the hand-reviewed
top-level pins. `requirements.lock` pins every transitive dependency with
sha256 hashes for all platforms and Python 3.10+; `install.sh` / `update.sh`
install it with `pip install --require-hashes`, then the package with
`--no-deps`, then run `pip check`. CI installs from the lock too.

After changing a pin in `requirements.txt` (and `pyproject.toml`), regenerate
the lock (needs [uv](https://docs.astral.sh/uv/)):

```bash
scripts/lock_requirements.sh
```

Transitive packages resolve only from releases at least 14 days old; the
top-level pins are exempt (they are reviewed by hand, and Dependabot's pip
`cooldown: default-days: 14` holds its bumps to the same rule).
`tests/test_requirements_lock.py` fails while the three files disagree.

**Dependabot PRs relock themselves.** Dependabot cannot regenerate the lock, so
`.github/workflows/dependabot-lock.yml` runs main's `lock_requirements.sh`
against each Dependabot pip PR and pushes the new `requirements.lock` with a
GitHub App token (a `GITHUB_TOKEN` push would not re-run CI). One-time setup:

1. GitHub → Settings → Developer settings → GitHub Apps → New GitHub App:
   webhook **off**, repository permission **Contents: Read and write** only,
   "Only on this account".
2. On the App page note the **Client ID**, generate a **private key**, and
   install the App on this repository only.
3. Repository → Settings → Secrets and variables → **Dependabot** (not
   Actions): `RELOCK_CLIENT_ID` and `RELOCK_APP_PRIVATE_KEY` (the whole `.pem`).
   Delete the local `.pem` afterwards.

Without the secrets the job fails on Dependabot PRs; relock by hand as above.

**Indirect dependencies get no Dependabot PRs or alerts**: GitHub's dependency
graph does not read `requirements.lock`. For an urgent fix in one (say a
starlette CVE), exempt it from the 14-day cutoff and relock:

```bash
LOCK_EXEMPT="starlette" scripts/lock_requirements.sh
```

Snapshot `history.db` from the Pi for real data locally:

```bash
mkdir -p db
# 1. Snapshot on the Pi into RAM-backed /dev/shm (never /tmp: it is on the SD card).
#    One read transaction, safe against the live WAL database. Check space first.
#    The path is your RSBS_DATA_DIR/history.db (default /var/lib/readsbstats).
echo "VACUUM INTO '/dev/shm/history.db'" | ssh your-pi.local \
  'df -h /dev/shm; nice -n19 ionice -c3 sqlite3 "file:/var/lib/readsbstats/history.db?mode=ro"'
# 2. Pull it, then delete it on the Pi.
rsync your-pi.local:/dev/shm/history.db ./db/
ssh your-pi.local 'rm /dev/shm/history.db'
# 3. Verify.
sqlite3 db/history.db "PRAGMA integrity_check"
```

The database file is owned by `readsbstats` but world-readable, so your SSH user
can run the `sqlite3` command itself. Never run `sqlite3 .backup` against the
live database — it restarts on every collector write and never finishes. If you
copy the raw files instead, copy `history.db` together with `history.db-wal`,
delete the copied `-shm`, then run `integrity_check`.

## Run the web server

```bash
bash scripts/dev.sh
```

Opens at `http://127.0.0.1:8080/`. `--reload` enabled — saving any `.py` restarts automatically. For SPA hot-reload:

```bash
( cd frontend && npm run dev )   # → http://127.0.0.1:5173/, proxies /api to :8080
```

`RSBS_ROOT_PATH=""` is required locally (no nginx proxy in dev mode).

## Test the collector

```bash
# Terminal 1 — generate a rotating aircraft.json
.venv/bin/python -m readsbstats.sim

# Terminal 2 — run the collector against it
RSBS_AIRCRAFT_JSON=/tmp/rsbs_sim.json RSBS_DB_PATH=./db/history.db \
  .venv/bin/python -m readsbstats.collector
```

## Running tests

```bash
.venv/bin/pytest                                              # 4397 Python tests
( cd frontend && npm test )                                   # 938 Vitest tests

# Coverage (CI gates the backend at 93%; frontend report is informational)
.venv/bin/pytest --cov=readsbstats --cov-report=term-missing
( cd frontend && npm run test:coverage )

# Refresh the /api/stats value-identity golden after an INTENTIONAL stats-output
# change, then review the diff to tests/fixtures/stats_identity_golden.json:
RSBS_RECORD_GOLDEN=1 .venv/bin/pytest tests/test_stats_compute_identity.py
```

> **Run the linter before pushing.** CI runs `eslint . --max-warnings 0` as a
> step of the main `test` job (Python 3.12 leg) and fails on any warning — `npm test` only runs Vitest and will
> **not** catch lint errors (e.g. `react-hooks/set-state-in-effect`). Run it
> locally so strict-lint failures don't surface only in CI:
>
> ```bash
> ( cd frontend && npm run lint )
> ```

### Playwright mobile UI tests

The full suite runs in CI on every PR as a separate `ui` job, inside the
`mcr.microsoft.com/playwright/python` container image (WebKit + Chromium
preinstalled); run it locally before pushing UI changes. A small
`playwright-version` job reads the exact `playwright==` pin in `pyproject.toml`
(`.github/scripts/playwright_version.py`) and the `ui` job uses it as the image
tag, so bumping the pin (by hand or by Dependabot) also moves the CI image. If
the new release's image is not on MCR yet, the image pull fails: re-run the job
later.

```bash
# One-time setup
pip install -e ".[ui-tests]"
playwright install chromium webkit

# Run
pytest tests/ui/ -v -m ui          # 84 tests (React SPA, 6 devices × pages)
pytest tests/ui/ -v -m ui -k "settings"   # single page
```

Screenshots saved to `tests/ui/screenshots/` (gitignored).

| Test file | Coverage |
|---|---|
| `tests/test_web.py` | FastAPI routes, filter helpers, cache, personal records |
| `tests/test_collector.py` | Haversine, flight detection, ghost/GS filters |
| `tests/test_notifier.py` | Telegram notifications, daily summary |
| `tests/test_purge_*.py` | Purge scripts (ghosts, bad GS, MLAT spikes) |
| `tests/test_route_enricher.py` | Route enrichment |
| `tests/test_icao_ranges.py` | ICAO address → country lookup |
| `tests/test_db_updater.py` | Aircraft/airline DB download |
| `tests/test_map.py` | `/map` routes and snapshot API |
| `tests/test_vdl2_*.py`, `tests/test_api_vdl2.py` | VDL2/ACARS: normalizer, parsers, ingest, `vdl2.db`, `/api/vdl2/*` |
| `tests/test_backfill_vdl2.py` | `scripts/backfill_vdl2_dumpvdl2.py` |
| `tests/test_mcp_*.py` | MCP server: auth, client allowlist, limits, output shaping, time parsing, tools, HTTP transport |
| `tests/test_mcp_token_cli.py` | `scripts/mcp_token.py` (add, new, list, revoke) |
| `tests/test_rollups.py`, `tests/test_posenc.py`, `tests/test_migrate_v6.py` | Daily rollups, scaled-integer position codecs, schema v5 → v6 migration |
| `tests/test_rebuild_rollups.py` | `scripts/rebuild_rollups.py`: rebuilding rollup days from `positions` |
| `tests/test_startup_check.py` | Interruptible startup `quick_check` |
| `tests/test_deploy_lib.py`, `tests/test_update_script.py` | Deploy helper functions and `scripts/update.sh` |
| `tests/test_systemd_units.py` | settings env file wiring in the systemd units and `install.sh` |
| `tests/test_ci_workflow.py` | CI workflow: the Playwright image tag follows the `pyproject.toml` pin |
| `tests/test_requirements_lock.py`, `tests/test_dependabot_lock_workflow.py` | `requirements.lock` agrees with the pins; `lock_requirements.sh`; the Dependabot relock workflow's safety properties and the pip/npm cooldown |
| `tests/ui/test_mobile_smoke.py` | Playwright: 84 tests across all pages and viewports |

### CI workflows

| Workflow | Runs on | What it does |
|---|---|---|
| `test.yml` (Tests) | push to `main`, every PR | pytest on Python 3.10–3.12 (the 3.12 leg adds coverage, the SPA build, ESLint and Vitest); in parallel, `playwright-version` and the `ui` job that depends on it |
| `shellcheck.yml` | push/PR touching `scripts/**.sh` | `shellcheck scripts/*.sh`; run it locally before changing a deploy script |
| `dependabot-lock.yml` (Dependabot lock) | Dependabot PRs touching `requirements.txt` / `pyproject.toml` | regenerates `requirements.lock` with main's `lock_requirements.sh` and pushes it with the relock App's token (skips everyone else) |
| `codeql.yml` (CodeQL) | push to `main`, every PR, weekly (Sunday 06:00 UTC) | CodeQL security scan of Python and JavaScript/TypeScript, one job per language |

## Build and deploy to the Pi

```bash
# Build the SPA (required when frontend/src/ changes)
( cd frontend && npm ci && npm run build )

# Sync and restart
rsync -avz --delete --delete-excluded \
  --exclude='.git' --exclude='__pycache__' --exclude='*.pyc' \
  --exclude='.venv' --exclude='*.egg-info' \
  --exclude='docs' --exclude='db' --exclude='.DS_Store' \
  --exclude='*.db' --exclude='*.db-wal' --exclude='*.db-shm' \
  --exclude='frontend/node_modules' --exclude='frontend/.vite' --exclude='frontend/coverage' \
  --exclude='internal_docs' --exclude='NOTES.md' --exclude='scratchpad.md' \
  --exclude='CLAUDE*.md' --exclude='.claude' --exclude='AGENTS.md' --exclude='GEMINI.md' \
  --exclude='.mcp.json' --exclude='.playwright-mcp' --exclude='.superpowers' \
  --exclude='.pytest_cache' --exclude='.coverage' \
  --exclude='tests/ui/screenshots' --exclude='*.tsbuildinfo' \
  ~/projects/readsbstats/ your-pi.local:/tmp/readsbstats/
ssh your-pi.local sudo bash /tmp/readsbstats/scripts/update.sh
```

`update.sh` refuses to run if `frontend/dist/` is missing, or if `frontend/src/`, `frontend/public/`, `index.html`, `vite.config.ts`, `package.json`, a `tsconfig*.json` or `package-lock.json` is newer than the build. It restarts `readsbstats-vdl2` and `readsbstats-mcp` only if they are active. The rsync goes to `dist.new/` then atomic-renames to `dist/` so a half-finished sync never serves a broken page.

## Frontend notes

`frontend/.npmrc` pins `registry=https://registry.npmjs.org/` — never remove this. Without it, a dev machine's `~/.npmrc` pointing at a company registry can bake internal URLs into `package-lock.json`, breaking CI.

The SPA is built with `vite build` and served from `frontend/dist/`. In production nginx serves `frontend/dist/assets/` directly, gzip-compressed and with long-cache headers; FastAPI keeps `/assets` as a fallback for direct `:8080` access.
