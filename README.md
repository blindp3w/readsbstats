# readsbstats

[![Tests](https://github.com/blindp3w/readsbstats/actions/workflows/test.yml/badge.svg)](https://github.com/blindp3w/readsbstats/actions/workflows/test.yml)
[![Release](https://img.shields.io/github/v/release/blindp3w/readsbstats)](https://github.com/blindp3w/readsbstats/releases/latest)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

Extended flight history and track logging for [readsb](https://github.com/wiedehopf/readsb) ADS-B receivers, with a web UI for browsing historical flights and statistics.

Designed to run alongside readsb, tar1090, and feed clients on a **Raspberry Pi 4** without overwhelming it.

readsb and tar1090 give you a great live view — readsbstats adds the other half: a persistent SQLite history of every flight, a full-featured browser UI for exploring it, Telegram notifications for military and watchlist aircraft, and a receiver health dashboard backed by months of metrics.

> 🤖 **About this project:** almost all of the code here was written by [Claude Code](https://claude.com/claude-code). The maintainer focused on what the app should do, not on how the code is written. It may not be the code an experienced developer would write by hand, but it does its job well and runs every day on the maintainer's own receiver.

## Contents

- [Screenshots](#screenshots)
- [Features](#features)
- [Requirements](#requirements)
- [Installation](#installation)
- [Security model](#security-model)
- [Resource usage](#resource-usage)
- [Project structure](#project-structure)
- [Documentation](#documentation)
- [Contributing](#contributing)
- [License](#license)

## Screenshots

| | |
|---|---|
| ![Live map](docs/screenshots/v2/map_v2_2.png) | ![Aircraft gallery](docs/screenshots/v2/gallery_v2_1.png) |
| Live map — Live / Rewind / HIST modes, bottom command bar, position heatmap, coverage overlay | Gallery — military, interesting, and anonymous (non-ICAO hex) aircraft with photos |
| ![Statistics](docs/screenshots/v2/statistics_v2_1.png) | ![Flight details](docs/screenshots/v2/flight_details_v2_1.png) |
| Statistics — summary tiles, hourly activity chart, DOW×hour heatmap, top-N datasets | Flight detail — photo, route, altitude/speed chart, full position log |
| ![Receiver metrics](docs/screenshots/v2/metrics_v2_2.png) | ![Polar range and top statistics](docs/screenshots/v2/statistics_v2_2.png) |
| Metrics — 9 health checks (baseline-aware) above 10 time-series charts (ECharts, LTTB) | Statistics — polar coverage range plot and top aircraft types, airlines, routes |

## Features

- Collects aircraft positions every 5 seconds from readsb's `aircraft.json`
- Groups positions into flights (30-minute silence gap = new flight); tracks ADS-B vs MLAT per position
- Stores everything in SQLite — no extra database server
- Aircraft details: registration, type, operator from [tar1090-db](https://github.com/wiedehopf/tar1090-db) (~620k aircraft), and extra military/interesting flags from [airplanes.live](https://airplanes.live/). The latter is on by default and receives your receiver's position with each request; `RSBS_ADSBX_ENABLED=0` turns it off
- Aircraft photos: Planespotters.net → airport-data.com → hexdb.io → Wikipedia type fallback; cached 30 days
- Military, interesting & anonymous (non-ICAO hex) aircraft detection, badges, and gallery
- Route enrichment via [adsbdb.com](https://www.adsbdb.com/) — origin/destination airport per flight
- Live map with **Live / Rewind / HIST** modes — rewind from "now" or jump to any moment within `map_history_hours` via a date+time picker; bottom command bar with playback scrubber, range pills, position heatmap, and coverage range overlay; responsive down to iPhone
- Telegram notifications for military, interesting, anonymous and watchlist aircraft and emergency squawks, a daily summary, and warnings when recording stops or the disk is nearly full; bot commands
- Aircraft watchlist — track by ICAO hex, registration, or callsign prefix
- CSV export of the flight history
- Feeders page with the status of your feed clients
- Optional **LLM access over MCP** ([`readsbstats-mcp`](docs/mcp.md), off by default): search flights, read statistics, live aircraft and receiver health, and edit the watchlist from an LLM client, with per-client bearer tokens, scopes and rate limits ([ADR-0022](docs/decisions/0022-llm-access-mcp.md))
- Receiver metrics dashboard with 10 time-series charts (Apache ECharts canvas, cross-panel hover sync, wheel/pinch zoom, LTTB downsampling) and 9 health checks. Off by default: set `RSBS_METRICS_ENABLED=1`
- Statistics dashboard — receiver-wide aggregates (top aircraft/airlines/routes/airports, hourly & daily activity, DOW×hour heatmap, polar coverage range). Shows the **last 7 days** by default; the all-time view is prepared in the background, so it opens quickly too
- Heatmap and coverage overlays come from daily summary tables, so they answer in milliseconds at any history size and keep their full history even when old positions are deleted
- Flights continue across collector restarts and deploys: an in-view flight keeps its id instead of being split in two
- Optional **VDL2 / ACARS** messages from a second SDR (off by default; frozen since 2.33.0, so it gets fixes but no new features: [ADR-0021](docs/decisions/0021-vdl2-frozen.md), [ADR-0023](docs/decisions/0023-vdl2-final-round.md)):
  - **Messages page:** live feed with filters and full-text search. Many message bodies are decoded to readable text, partly by [`@airframes/acars-decoder`](https://github.com/airframes/acars-decoder); the raw text is always there
  - **Flight page:** the aircraft's messages, block times (Out → Off → On → In), the route the aircraft reports, its reported positions on the map, and winds aloft
  - **Elsewhere:** reported positions on the live map, a "has ACARS" filter in History, a Stats card, and signal and SNR charts on the Metrics page
  - **Decoder:** [dumpvdl2](https://github.com/szpajder/dumpvdl2) is recommended. [vdlm2dec](https://github.com/TLeconte/vdlm2dec) works with fewer features (ACARS only: no controller messages, no ADS-C, no signal levels)
  - Messages are stored in their own database. Setup: [Operations](docs/operations.md#vdl2--acars-ingest)
- Unit switching: Aeronautical / Metric / Imperial — persisted in browser
- Safe against crashes and power cuts: after an unclean stop the database is checked before anything is written, and a damaged one is never written to by the collector (see [Operations](docs/operations.md#database-integrity--startup-recovery)). Weekly and monthly integrity checks run on timers

## Requirements

- A Raspberry Pi 4 or any other 64-bit Linux machine (ARM or x86) with systemd. Developed and used daily on Ubuntu 24.04; other current distributions, such as Debian or Raspberry Pi OS (64-bit), should work too
- [readsb by wiedehopf](https://github.com/wiedehopf/readsb) writing JSON to `/run/readsb/`
- Python 3.10+
- nginx (for the `/stats/` reverse proxy)
- `python3-venv` (Debian/Ubuntu), `rsync`, `sqlite3` (backup before an update) and `curl` (health check after a start) on the Pi
- Node 22+ and `rsync` on the computer where you build the frontend
- Only for the optional [MCP server](docs/mcp.md): systemd 250 or newer (Ubuntu 22.04 has 249)

## Installation

```bash
# 0. Build the SPA on your Mac/PC (Node 22+; frontend/dist/ is not in git and the Pi never installs Node)
( cd frontend && npm ci && npm run build )

# 1. Sync source to the Pi (from your Mac/PC)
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
  /path/to/readsbstats/ pi@your-pi:/tmp/readsbstats/

# 2. SSH into the Pi and run the installer as root
ssh pi@your-pi
sudo bash /tmp/readsbstats/scripts/install.sh
```

The installer needs a current `frontend/dist` (step 0). It:

- creates the system user `readsbstats`
- installs the application in `/opt/readsbstats/`, with Python packages pinned and checked by hash
- creates the database in the data directory (`RSBS_DATA_DIR`, default `/var/lib/readsbstats`; see [Operations](docs/operations.md#data-directory)) and imports the aircraft and airline data
- installs and starts the systemd services, and finishes once `/api/health` answers `ok`

Then set your receiver's coordinates in the settings file, `/etc/readsbstats/readsbstats.env`. The installer has created it with the common options commented out; the full list is in [Configuration](docs/configuration.md):

```ini
RSBS_LAT=YOUR_LATITUDE
RSBS_LON=YOUR_LONGITUDE
```

Restart the services: `sudo systemctl restart readsbstats-collector readsbstats-web`. The web UI is reachable once nginx is set up, see [below](#nginx-setup).

**Map basemap key.** The maps use CARTO Dark Matter tiles, which now require a
free API key — without one they render as "API KEY REQUIRED" placeholders. Get a
key at <https://carto.com/basemaps/apikey/> and add it to the same file, then
restart `readsbstats-web`:

```ini
RSBS_CARTO_API_KEY=YOUR_CARTO_KEY
```

The key is sent with every tile request, so it is visible to anyone who can
open the map — that is how CARTO keys are designed to be used. It is kept out
of the repo and the built bundle; the Settings page only shows whether it is set.

### nginx setup

The included conf rate-limits the API with `limit_req zone=rsbs_api`, so first declare the zone once in the `http {}` block of `nginx.conf` (not inside `server {}`) — `nginx -t` fails without it:

```nginx
limit_req_zone $binary_remote_addr zone=rsbs_api:1m rate=10r/s;
```

Then add one line to your nginx `server {}` block:

```nginx
server {
    include /opt/readsbstats/nginx-readsbstats.conf;
}
```

Test and reload with `sudo nginx -t && sudo systemctl reload nginx`, then open **`http://YOUR_PI_IP/stats/`**. The conf file proxies `/stats/` to uvicorn at `127.0.0.1:8080` and serves the SPA's hashed asset bundles directly, compressed and with long-cache headers.

## Security model

readsbstats has **no built-in authentication or authorization**. It is designed to run bound to `127.0.0.1:8080` behind nginx on a **trusted LAN**. Anyone who can reach the web port can read all flight data and call every mutating endpoint (watchlist add/delete); those are guarded only by the CSRF header.

- **The `X-Requested-With` CSRF header is not authentication.** It only blocks cross-site form posts from a browser; it does not identify or authorize a caller. Do not treat it as an access control.
- **Set `RSBS_ALLOWED_HOSTS`** to the host names you use (for example `your-pi.local`). It stops web pages on foreign domains from reaching the API through your browser (DNS rebinding). Access by IP address needs no entry.
- **If you expose the UI beyond a trusted LAN, put an authenticating reverse proxy in front** (HTTP basic auth, an OAuth2 proxy, or a VPN/Tailscale). Do not publish `127.0.0.1:8080` directly to the internet.
- Requests to other services go through one guard (`http_safe.py`): HTTPS only, public addresses only, no redirects. The web UI shows photos only from known photo hosts.
- The optional MCP server ([`readsbstats-mcp`](docs/mcp.md), off by default) has its own per-client bearer tokens (stored as SHA-256 hashes), scopes and rate limits, and reaches the data only through loopback. Bind it to a trusted address and firewall its port.

See [Operations → Deployment security](docs/operations.md#deployment-security) for the full trust model.

## Resource usage

| Service | CPU quota | Memory limit |
|---|---|---|
| collector | 50% | 1024 MB |
| web server | 50% | 1024 MB |
| VDL2 ingest (`readsbstats-vdl2`, opt-in) | 50% | 768 MB |
| MCP server (`readsbstats-mcp`, opt-in) | 25% | 256 MB |

Database size (schema v6, traffic-dependent): on a busy receiver, `history.db` plateaus at about 1.8 GB with 180-day position retention (`RSBS_RETENTION_DAYS=180`; recommended) — measured 1.82 GB for 20.5 M position rows and 228 k flights, roughly 89 bytes per position row including indexes. Before the plateau it grows by about 300 MB/month on that receiver; without retention it keeps growing at the same rate.

## Project structure

```
readsbstats/
├── src/readsbstats/            # Python package
│   ├── collector.py            # Polling daemon, flight detection, writes
│   ├── web.py                  # FastAPI app factory + lifespan + SPA-shell routes
│   ├── cache.py                # Response cache + map-cache prewarmer thread
│   ├── api/                    # Per-domain APIRouter modules
│   │   ├── _deps.py            # DB connection seam, shared SQL/allowlists, _csrf_check
│   │   ├── _photos.py          # Photo-fetch ladder, per-type async locks, upstream retry gate
│   │   ├── flights.py          # /api/flights*, /api/flights/{id}/*
│   │   ├── aircraft.py         # /api/aircraft/*, /api/airlines/*, /api/types/*
│   │   ├── stats.py            # /api/stats, /api/stats/records, /api/stats/polar
│   │   ├── map.py              # /api/map/*, /api/live
│   │   ├── feeders.py          # /api/feeders + systemd/port checkers
│   │   ├── settings.py         # /api/settings + _settings_* helpers
│   │   ├── watchlist.py        # /api/watchlist GET/POST/DELETE
│   │   ├── airspace.py         # /api/airspace
│   │   ├── health.py           # /api/health, /api/metrics, /api/metrics/health
│   │   ├── dates.py            # /api/dates
│   │   └── vdl2.py             # /api/vdl2/* (opt-in; reads the separate vdl2.db)
│   ├── database.py             # SQLite schema, WAL, migrations
│   ├── config.py               # RSBS_* env vars
│   ├── schemas.py              # Pydantic response contracts for the hot /api/* endpoints
│   ├── cleaners.py             # Input normalization + lat/lon/ICAO validators
│   ├── http_safe.py            # SSRF-safe HTTP helpers (HTTPS-only; plain-http loopback for MCP)
│   ├── photo_sources.py        # Planespotters → airport-data → hexdb → Wikipedia; type retry gate
│   ├── enrichment.py           # In-process caches for aircraft/airline/override lookups
│   ├── adsbx_enricher.py       # airplanes.live area-poll enricher
│   ├── route_enricher.py       # Callsign → route via adsbdb.com
│   ├── db_updater.py           # Weekly aircraft/airline database refresh
│   ├── icao_ranges.py          # 24-bit Mode-S → country, anonymous-aircraft SQL
│   ├── metrics_collector.py    # Receiver metrics from readsb stats.json (opt-in)
│   ├── notifier.py             # Telegram notifications
│   ├── outage_log.py           # Logs a lasting failure once, not on every retry
│   ├── rollups.py              # Daily heatmap/coverage rollups (collector-maintained)
│   ├── posenc.py               # Scaled-integer codecs for positions columns (schema v6)
│   ├── downsample.py           # LTTB downsampling for chart endpoints
│   ├── health.py               # Receiver health checks
│   ├── geo.py                  # haversine_nm, bearing
│   ├── startup_check.py        # Interruptible PRAGMA quick_check at service start
│   ├── sim.py                  # Dev-only aircraft.json simulator
│   ├── vdl2_collector.py       # Opt-in VDL2/ACARS ingest service (UDP → vdl2.db)
│   ├── mcp_server/             # Opt-in MCP server for LLM access (ADR-0022)
│   └── vdl2/                   # VDL2/ACARS parsing + separate vdl2.db
│       ├── db.py               # vdl2.db schema + idempotent migrate()
│       ├── normalize.py        # vdlm2dec / dumpvdl2 JSON → one record
│       ├── atn.py              # ATN CPDLC intents + CM logon
│       ├── oooi.py             # OOOI block times + routes (Q-series, labels 49/26/20, CM)
│       ├── positions.py        # Precise positions via label → parser whitelist
│       ├── m1bpos.py           # #M1BPOS positions + filed routes
│       ├── rte.py              # Teledyne RTE filed routes
│       ├── h1rep.py            # H1 position reports (ABS/EB0/SB0, CF, POS-)
│       ├── h1route.py          # Dep/dest city pairs from H1 formats (R64/ABS/B44/FST01)
│       └── adsc.py             # ADS-C positions from dumpvdl2 raw JSON
├── scripts/
│   ├── _deploy_lib.sh          # Shared by install.sh/update.sh: data dir, unit rendering, backup pruning, dist check, health wait
│   ├── _purge_helpers.py       # Shared helpers for the purge_* scripts
│   ├── dev.sh                  # Local dev server against ./db/history.db
│   ├── install.sh              # First-time installer
│   ├── update.sh               # Code sync + restart + optional DB update
│   ├── lock_requirements.sh    # Dev: regenerate the hashed lock files (uv)
│   ├── backfill_vdl2_dumpvdl2.py # One-shot: backfill VDL2 rows after dumpvdl2-related upgrades
│   ├── migrate_v6.py           # One-shot offline migration: schema v5 → v6
│   ├── check_db.py             # SQLite integrity checker (also run by the systemd timers)
│   ├── mcp_token.py            # MCP client tokens: add, new, list, revoke
│   ├── notify-telegram-failure.sh # Telegram alert on systemd unit failure (OnFailure=)
│   ├── import_rrd.py           # Import graphs1090 RRD history into receiver_stats
│   ├── purge_ghosts.py         # One-shot: remove ghost positions
│   ├── rebuild_rollups.py      # One-shot: rebuild daily rollups from positions (dry run by default)
│   ├── purge_bad_gs.py         # One-shot: null implausible gs values
│   └── purge_mlat_gs_spikes.py # One-shot: null MLAT gs spikes
├── frontend/                   # React 19 + Vite 8 SPA (979 Vitest tests)
├── tests/                      # pytest (4587 tests) + Playwright UI (119 tests)
├── static/airspace/            # Bundled airspace GeoJSON (served by /api/airspace)
├── systemd/                    # Service + timer unit files
└── docs/                       # Public documentation
    ├── configuration.md        # All RSBS_* environment variables
    ├── api.md                  # API endpoints + database schema
    ├── integrations.md         # Telegram setup + ghost/GS filtering
    ├── operations.md           # Updating, maintenance, useful commands
    ├── development.md          # Local dev, testing, build, deploy
    ├── mcp.md                  # Optional MCP server (LLM access)
    ├── dumpvdl2-airspy-mini.md # Running dumpvdl2 on an Airspy Mini
    ├── README.md               # Documentation index
    ├── decisions/              # Architecture Decision Records
    └── screenshots/            # UI screenshots
```

## Documentation

Full guides live in [`docs/`](docs/), grouped by reference / how-to / explanation:

| Guide | Contents |
|---|---|
| [Configuration](docs/configuration.md) | All `RSBS_*` settings, logging, database crash safety |
| [API Reference](docs/api.md) | All API endpoints, SPA routes, database schema |
| [Integrations](docs/integrations.md) | Telegram setup, bot commands, ghost/GS filtering |
| [MCP server](docs/mcp.md) | Optional LLM access: enabling, client tokens, client setup, tool list |
| [Operations](docs/operations.md) | Updating code, DB sync, useful commands, backups |
| [Troubleshooting](docs/troubleshooting.md) | No data, a stuck collector, a blank page or map |
| [Development](docs/development.md) | Local setup, tests, build, deploy to Pi, releases |
| [dumpvdl2 on an Airspy Mini](docs/dumpvdl2-airspy-mini.md) | Driving dumpvdl2 from an Airspy Mini via external IQ resampling |
| [Architecture decisions](docs/decisions/) | ADRs for key technical choices |

## Contributing

Bug reports and pull requests are welcome — see [CONTRIBUTING.md](CONTRIBUTING.md) for setup and style guidelines. This project follows the [Code of Conduct](CODE_OF_CONDUCT.md).

## License

MIT — see [`LICENSE`](LICENSE).

The bundled frontend (`frontend/dist/`) includes Apache ECharts (Apache-2.0)
and other open-source libraries. Required attribution lives in
[`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md).
