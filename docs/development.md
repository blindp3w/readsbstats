# Development

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install --require-hashes -r requirements-build.lock  # pip, setuptools
.venv/bin/pip install --require-hashes -r requirements.lock        # same set as the Pi
.venv/bin/pip install -r requirements-dev.txt                      # pytest, coverage
.venv/bin/pip install --no-deps --no-build-isolation -e .
```

### Dependencies and the lock file

`requirements.txt` (mirrored in `pyproject.toml`) holds the hand-reviewed
top-level pins. `requirements.lock` pins every transitive dependency with
sha256 hashes for all platforms and Python 3.10+. `requirements-build.txt` and
`requirements-build.lock` do the same for the two build tools, pip and
setuptools.

`install.sh` and `update.sh` first download every package of both locks (wheels
only, hashes checked) and only then change the installed code or packages. They install offline from
that download: the build tools, the libraries, then the package itself with
`--no-deps --no-build-isolation`, so that no unpinned setuptools is fetched and
run as root. `pip check` comes last. CI installs from the locks too.

After changing a pin in `requirements.txt` (and `pyproject.toml`) or
`requirements-build.txt`, regenerate the locks (needs [uv](https://docs.astral.sh/uv/)):

```bash
scripts/lock_requirements.sh
```

Transitive packages resolve only from releases at least 14 days old; the
top-level pins are exempt (they are reviewed by hand, and Dependabot's pip
`cooldown: default-days: 14` holds its bumps to the same rule).
`tests/test_requirements_lock.py` fails while the files disagree. The script
never runs a package's build code (`uv --no-build`).

**Dependabot PRs relock themselves.** Dependabot cannot regenerate the lock, so
`.github/workflows/dependabot-lock.yml` runs main's `lock_requirements.sh`
against each Dependabot pip PR and pushes the new lock files with a GitHub App
token (a `GITHUB_TOKEN` push would not re-run CI). The token is created only
after the locks are resolved. One-time setup:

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
graph does not read `requirements.lock`. The weekly `Dependency audit` workflow
checks both locks with pip-audit, and the npm packages that ship to the browser
with `npm audit`; a finding fails the run. For an urgent fix in an indirect
package (say a starlette CVE), exempt it from the 14-day cutoff and relock:

```bash
LOCK_EXEMPT="starlette" scripts/lock_requirements.sh
```

### Real data from the Pi

Take a snapshot of `history.db`:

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

Open `http://127.0.0.1:8080/stats/` (build the SPA first: `( cd frontend && npm ci && npm run build )`). `--reload` is enabled — saving any `.py` restarts automatically. For SPA hot-reload:

```bash
( cd frontend && npm run dev )   # → http://127.0.0.1:5173/, proxies /api to :8080
```

Leave `RSBS_ROOT_PATH` at its default `/stats`. The SPA is built for that prefix, so with an empty value the page stays blank.

## Test the collector

```bash
# Terminal 1 — generate a rotating aircraft.json
.venv/bin/python -m readsbstats.sim

# Terminal 2 — run the collector against it
mkdir -p db
RSBS_AIRCRAFT_JSON=/tmp/rsbs_sim.json RSBS_DB_PATH=./db/history.db \
  .venv/bin/python -m readsbstats.collector
```

## Running tests

```bash
.venv/bin/pytest                                              # 4587 Python tests
( cd frontend && npm test )                                   # 979 Vitest tests

# Coverage (CI gates src/ and scripts/ at 95% with branches; frontend report is informational)
.venv/bin/pytest --cov --cov-report=term-missing
( cd frontend && npm run test:coverage )

# Refresh the /api/stats value-identity golden after an INTENTIONAL stats-output
# change, then review the diff to tests/fixtures/stats_identity_golden.json:
RSBS_RECORD_GOLDEN=1 .venv/bin/pytest tests/test_stats_compute_identity.py
```

> **Run the linters before pushing.** CI runs them in the main `test` job (Python
> 3.12 leg) and fails on any finding; the test commands above do **not** include
> them. Ruff checks for real mistakes only (rules `F` and `B`, see `pyproject.toml`).
>
> ```bash
> .venv/bin/ruff check .
> ( cd frontend && npm run lint && npm run format:check )   # `npm run format` fixes the formatting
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
.venv/bin/pip install -e ".[ui-tests]"
.venv/bin/playwright install chromium webkit

# Run
.venv/bin/pytest tests/ui/ -v -m ui          # 119 tests (React SPA, 6 devices × pages)
.venv/bin/pytest tests/ui/ -v -m ui -k "settings"   # single page
```

The accessibility scan reads axe-core from `frontend/node_modules`, so run
`npm ci` and build the SPA first.

| Test file | Coverage |
|---|---|
| `tests/test_web.py` | FastAPI routes, filter helpers, cache, personal records |
| `tests/test_collector.py`, `tests/test_collector_*.py` | Flight detection, ghost and speed filters, MLAT outliers, behaviour without readsb or with a failing database |
| `tests/test_database.py`, `tests/test_db_integrity.py`, `tests/test_check_db.py` | Schema and migrations, handling of a damaged database, `scripts/check_db.py` |
| `tests/test_http_safe.py`, `tests/test_nginx_conf.py` | Guard for outbound requests, nginx configuration |
| `tests/test_health.py`, `tests/test_metrics_collector.py`, `tests/test_import_rrd.py` | Health checks, receiver metrics, RRD import |
| `tests/test_notify_telegram_failure.py` | The systemd failure alert script |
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
| `tests/test_systemd_units.py` | systemd units: settings files, sandbox, limits, timers, failure alerts; how `install.sh` installs them |
| `tests/test_ci_workflow.py` | CI workflow: the Playwright image tag follows the `pyproject.toml` pin |
| `tests/test_requirements_lock.py`, `tests/test_dependabot_lock_workflow.py` | The lock files agree with the pins; `lock_requirements.sh`; the Dependabot relock workflow's safety properties and the pip/npm cooldown |
| `tests/test_audit_workflow.py` | The weekly dependency audit covers both lock files and the npm packages |
| `tests/test_frontend_contract.py` | The TypeScript API types name the same fields as `schemas.py` |
| `tests/ui/test_mobile_smoke.py` | Playwright: all pages on six devices, and that the Settings page and `/api/settings` never show the Telegram token or chat ID |
| `tests/ui/test_vdl2_page.py` | Playwright: the VDL2 page and the flight page's ACARS card, on a server with VDL2 on |
| `tests/ui/test_accessibility.py` | Playwright: axe-core (WCAG 2.x A and AA) on every page, phone and desktop width |

### CI workflows

| Workflow | Runs on | What it does |
|---|---|---|
| `test.yml` (Tests) | push to `main`, every PR | pytest on Python 3.10–3.12 (the 3.12 leg adds coverage, the Ruff check, the SPA build, ESLint, the Prettier check and Vitest); in parallel, `playwright-version` and the `ui` job that depends on it |
| `shellcheck.yml` | push/PR touching `scripts/**.sh` | `shellcheck scripts/*.sh`; run it locally before changing a deploy script |
| `dependabot-lock.yml` (Dependabot lock) | Dependabot PRs touching `requirements.txt`, `requirements-build.txt` or `pyproject.toml` | regenerates the lock files with main's `lock_requirements.sh` and pushes them with the relock App's token (skips everyone else) |
| `audit.yml` (Dependency audit) | weekly (Monday 05:17 UTC), by hand | pip-audit on both lock files, `npm audit --omit=dev`; fails when a deployed package has a known vulnerability |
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
  --exclude='.pytest_cache' --exclude='.ruff_cache' --exclude='.coverage' \
  --exclude='tests/ui/screenshots' --exclude='*.tsbuildinfo' \
  ~/projects/readsbstats/ your-pi.local:/tmp/readsbstats/
ssh -t your-pi.local sudo bash /tmp/readsbstats/scripts/update.sh
```

`update.sh` downloads the Python packages before it changes anything (see [Dependencies and the lock file](#dependencies-and-the-lock-file)). It refuses to run if `frontend/dist/` is missing, or if `frontend/src/`, `frontend/public/`, `index.html`, `vite.config.ts`, `package.json`, a `tsconfig*.json` or `package-lock.json` is newer than the build. It restarts `readsbstats-vdl2` and `readsbstats-mcp` only if they are active. It copies the new frontend to `dist.new/` and then renames it to `dist/`, so a half-finished copy is never served.

## Making a release

Every merge to `main` is a release (the maintainer does this part):

1. In the pull request, set `version` in `pyproject.toml` and add a `CHANGELOG.md` entry with the same version. Describe what the user notices first, and say whether an upgrade needs a manual step.
2. Update the test counts in `README.md` and in this file if they changed.
3. `main` is protected: changes arrive only by pull request, with the Python tests, the UI tests and both CodeQL scans green, for the owner too. These checks are required by name, so if you rename a CI job or change the Python versions, update the list under Settings → Branches as well. Wait for green CI, then merge with a merge commit (no squash: `.git-blame-ignore-revs` names commits by their hash).
4. When the `Tests` run on `main` is green, put an annotated tag on the merge commit and publish the release with the changelog entry as its text:

   ```bash
   git switch main && git pull
   git tag -a vX.Y.Z -m "vX.Y.Z: short title"
   git push origin vX.Y.Z
   gh release create vX.Y.Z --verify-tag --title "vX.Y.Z: short title" --notes-file notes.md
   ```

5. Build the SPA from that commit and deploy it as above.

## Frontend notes

`frontend/.npmrc` pins `registry=https://registry.npmjs.org/` — never remove this. Without it, a dev machine's `~/.npmrc` pointing at a company registry can bake internal URLs into `package-lock.json`, breaking CI.

The SPA is built with `vite build` and served from `frontend/dist/`. In production nginx serves `frontend/dist/assets/` directly, gzip-compressed and with long-cache headers; FastAPI keeps `/assets` as a fallback for direct `:8080` access.
