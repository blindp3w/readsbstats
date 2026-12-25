# API Reference

The web server exposes a JSON API at `http://YOUR_PI_IP/stats/api/`.

When [`RSBS_ALLOWED_HOSTS`](configuration.md#web-server) is set, a request with any other host name gets a plain-text 400. IP addresses and `localhost` always work.

Most lists take `limit` (default `RSBS_PAGE_SIZE` = 100, max `RSBS_MAX_PAGE_SIZE` = 500) and `offset` (≤ 500000). Times are Unix epoch seconds unless stated otherwise.

## Flights

| Method | Path | Description |
|---|---|---|
| GET | `/api/flights` | Flight list, see [filters and sorting](#flight-filters-and-sorting) and `limit`/`offset`. Returns `{total, limit, offset, flights}`. |
| GET | `/api/flights/export.csv` | The same list as CSV, with the same filters and sorting but no `limit`/`offset`. Streamed, at most `RSBS_MAX_EXPORT` rows (default 50000). `first_seen` and `last_seen` are written as `YYYY-MM-DD HH:MM` in **UTC**. A text cell that starts with `=`, `+`, `-`, `@`, a tab or a line break gets a leading `'`, so that a spreadsheet does not run it as a formula. The file is named `flights_YYYY-MM-DD.csv` when `date` is set, otherwise `flights.csv`. |
| GET | `/api/flights/{id}` | Flight detail (metadata + other flights by the same aircraft). The raw position timeline is **not** embedded by default — `positions` is an empty list. Pass `?include_positions=true` to embed the full list (the SPA instead uses the two endpoints below). Also returns the configured `receiver_lat` / `receiver_lon`. On this and the three `/api/flights/{id}/…` routes below, an `id` below 1 or above the SQLite integer range returns 422; an unknown `id` returns 404. |
| GET | `/api/flights/{id}/positions` | Paginated raw positions for the inspection table. `limit` (default 1000, max 2000), `offset`. Returns `{total, limit, offset, positions}`. |
| GET | `/api/flights/{id}/positions/chart` | LTTB-downsampled positions for chart/map rendering. `target` (default 500, max 2000). Returns `{total, target, positions}`. |
| GET | `/api/flights/{id}/photo` | Aircraft photo via 6-step ladder: specific-ICAO cache → type cache → DB join → Planespotters/airport-data/hexdb fetch → type probe → Wikipedia. `is_type_photo: bool` in response. |

### Flight filters and sorting

| Parameter | Matches |
|---|---|
| `callsign`, `registration` | The start of the value |
| `icao`, `aircraft_type`, `squawk` | The exact value |
| `source` | `adsb`, `mlat`, `mixed` or `other` |
| `flags` | `military`, `interesting` (without military ones) or `anonymous` (without either) |
| `origin`, `dest`, `airport` | A 4-character ICAO airport code from route enrichment; `airport` matches either end. An invalid code returns 400 |
| `from`, `to` | First sighting, as epoch seconds; `to` is exclusive. Values outside ±10¹⁰ return 422 |
| `date`, `date_from`, `date_to` | First sighting, as `YYYY-MM-DD` in the receiver's local time; the last day is included in full. A malformed or impossible date returns 400 |
| `has_acars` | `true`: only flights with ACARS messages. Works only with [VDL2](#vdl2--acars-opt-in) on and `vdl2.db` readable, otherwise ignored. In that case every row of the flight list (not the CSV) also has `has_acars` (0 or 1) |

If several date parameters are sent, `date` wins over `from`/`to`, and those win over `date_from`/`date_to`.

`sort_by` is one of `first_seen` (default), `icao_hex`, `callsign`, `registration`, `aircraft_type`, `primary_source`, `duration_sec`, `max_alt_baro`, `max_gs`, `max_distance_nm`, `total_positions`, `origin_icao` and `dest_icao`; an unknown value means `first_seen`. `sort_dir` is `asc`, anything else means descending.

## Aircraft

| Method | Path | Description |
|---|---|---|
| GET | `/api/aircraft/{icao}/flights` | All flights of one aircraft, with totals, its country and `aircraft_info` (registration, type code, type description, flags). Sorting as for `/api/flights`, `limit`/`offset`. `aircraft_info` takes each value from the latest flight, then `aircraft_db`, then `adsbx_overrides`. A malformed address returns 404; an address without flights returns 200 with `total: 0`. |
| GET | `/api/aircraft/{icao}/photo` | Aircraft photo — same 6-step ladder; `is_type_photo: true` when serving a type-level fallback. Returns `null` without any upstream lookup (and without caching anything) for an ICAO with no flight and no `adsbx_overrides` row, i.e. one that neither this receiver has seen nor airplanes.live has reported near it. |
| GET | `/api/aircraft/flagged` | Flagged aircraft (military / interesting / anonymous). `flags=military\|interesting\|anonymous` to filter one kind. Sort with `sort_by` (`last_seen` (default), `first_seen`, `flight_count`, `registration`, `aircraft_type`) and `sort_dir` (`asc`, otherwise `desc`); paginate with `limit` (default `RSBS_PAGE_SIZE`, max `RSBS_MAX_PAGE_SIZE`) and `offset` (≤ 500000). Aircraft with the same sort value are ordered by ICAO address. Cached 60 s. At most one uncached request computes at a time and four wait (up to 20 s); others get **503** with `Retry-After`. A request over 50 s gets **504**. |

`type_desc` always describes the type code in the same row. In lists and statistics it is `""` when no source describes that code; `aircraft_info` then uses any description of the code from `aircraft_db`.

## Statistics

| Method | Path | Description |
|---|---|---|
| GET | `/api/stats` | Aggregate stats: summaries, hourly/daily breakdowns (the hourly, weekday-heatmap and daily-unique buckets are in receiver local time), top routes/airports/types/airlines, furthest aircraft. Optional `from`/`to` (Unix epoch, half-open `[from, to)`, within ±10¹⁰, else 422) restrict it to a window; with neither it is the all-time payload, except that `daily_unique_aircraft` covers only the last 30 days. `daily_unique_aircraft` rows are `{day, unique_aircraft, flights, positions}`. Cached 2 h (the all-time payload is prewarmed; each distinct `from`/`to` window is cached under its own key). The `lifetime` totals of a window come from the cached all-time payload when there is one, so they can be a few hours old (4 h at most). At most one uncached request computes at a time and four wait (up to 20 s); others get **503** with `Retry-After`. A request over 50 s gets **504**. |
| GET | `/api/stats/records` | All-time personal records: furthest, fastest, highest, longest |
| GET | `/api/stats/polar` | Max detection range per 10° of bearing (36 buckets) |
| GET | `/api/dates` | Per-day flight counts (receiver local time) for the most recent 365 days with flights, newest first. Cached 600 s. |

## Map

| Method | Path | Description |
|---|---|---|
| GET | `/api/live` | Currently tracked aircraft (used by nav badge). Lists only flights whose latest position is within `RSBS_FLIGHT_GAP` (default 1800 s), so rows frozen while the collector is stopped are hidden. `last_seen` and `seconds_ago` use the latest position, not the time the flight opened, and the list is ordered by that. |
| GET | `/api/map/snapshot` | Every aircraft with a position in the 10 minutes up to `at`; used by the live map and by rewind. Returns `{at, is_live, receiver_lat, receiver_lon, aircraft}`. `at` (Unix epoch; default now = live mode) must not be more than 60 s in the future nor older than `RSBS_MAP_HISTORY_HOURS` (default 24, min 1) by more than 60 s, else 400 (a negative value or one above 10¹⁰ → 422). `trail` = trail positions per aircraft (default 10, capped at 50; `0` disables). |
| GET | `/api/map/heatmap` | Position density grid for heatmap overlay. `window`: `24h`/`7d`/`30d`/`all` (default `7d`; any other value → 400). GZip-compressed; per-window cache (5 min–6 h). `7d`/`30d`/`all` are served from the daily rollup tables and are UTC-day-quantized (last N full days + today-so-far); `24h` is an exact rolling window over raw positions. `points` are `[lat, lon, weight]`; `24h`/`7d` use 0.01° cells, `30d`/`all` 0.1° cells, and every window scales weights against its densest 0.1° cell (= 10), so a 0.1° point carries the same heat as the 0.01° points it replaces. |
| GET | `/api/map/basemap` | Basemap raster tile URL templates for the SPA map: `{"tiles": [...], "keyed": bool}`. With `RSBS_CARTO_API_KEY` set, one keyed `https://basemaps.cartocdn.com/rastertiles/dark_all/{z}/{x}/{y}.png?key=…` URL; otherwise the four legacy keyless `{a-d}.basemaps.cartocdn.com/dark_all` URLs. `Cache-Control: private`. |
| GET | `/api/map/coverage` | Receiver coverage polygon. `window`: `24h`/`7d`/`30d`/`all` (default `7d`; any other value → 400). 36-point polygon, one vertex per 10° bearing bucket. Same window semantics as the heatmap: `≥7d` from rollups, day-quantized; `24h` exact rolling. |
| GET | `/api/airspace` | Airspace zones as GeoJSON ([Configuration](configuration.md#airspace-data)). Not used by the web UI. Cached 1 h. |

## Watchlist

| Method | Path | Description |
|---|---|---|
| GET | `/api/watchlist` | List all watchlist entries. `airborne` is set only for `icao` entries. |
| POST | `/api/watchlist` | Add entry: `{match_type, value, label?}`; `match_type` is `icao`, `registration` or `callsign_prefix` (the value is lower-cased and shape-checked per type). Returns 201; 422 on an invalid `match_type`/`value`; 409 if the entry already exists. Requires `X-Requested-With: XMLHttpRequest` (403 without it). |
| DELETE | `/api/watchlist/{id}` | Remove entry (204; 404 if unknown; 422 for an `id` below 1 or above the SQLite integer range). Requires `X-Requested-With: XMLHttpRequest`, like POST. |

The two watchlist writes are the only mutating (POST/DELETE) endpoints; everything else is read-only.

## VDL2 / ACARS (opt-in)

Registered only when `RSBS_VDL2_ENABLED` is set. Read-only; queries the separate
`vdl2.db`; typed via `schemas.Vdl2*` response models. When the feature is disabled
the routes do not exist, so every `/api/vdl2/*` request gets the same JSON `404` as
any other unmatched `/api/*` path (v2.28.2+). When enabled but `vdl2.db` can't be
opened/queried, endpoints return **503 `{"detail": "VDL2 database unavailable"}`**.
`since` and `until` are epoch seconds and not negative; `until <= since` returns 400
(422 on `/api/vdl2/positions/{icao_hex}`). Runtime availability is
exposed at `/api/health` → `vdl2.available` (the SPA gates surfaces on it).

| Method | Path | Description |
|---|---|---|
| GET | `/api/vdl2/messages` | Newest-first feed, `{messages, next_before_id}`, see [message rows](#message-rows). Query: `limit` (≤ 100), `before_id` (next page), `label`, `hex` and `reg` (the start of the value), `since`/`until`, `q` (full-text search), `fragments` (default `false`; `true` includes superseded blocks). |
| GET | `/api/vdl2/messages/{icao_hex}` | The same for one aircraft (6-hex ICAO address): `limit`, `before_id`, `q`, `since`/`until`, `fragments`. Used by the ACARS panel on the flight page. |
| GET | `/api/vdl2/stats` | `{total, last_hour, aircraft, top_labels[], top_airlines[], hourly[24], ground_stations[], flights_overlap_pct}`, see [VDL2 statistics](#vdl2-statistics). `summary=true` returns only the first three. Cached for about 30 s. |
| GET | `/api/vdl2/timeseries` | Received frames per minute, in total and for the 6 busiest frequencies, over `from`/`to` (default: last 24 h). Columnar like `/api/metrics`: `{bucket_seconds, metrics:["rate", <freq>…], freqs[], total, newest_ts, newest_age_sec, data:[[ts…],[rate…],…]}`. Buckets grow with the window, from 60 s to 14400 s; empty ones are 0. Partial blocks count too. `to <= from` or a window over about 366 days → 400. |
| GET | `/api/vdl2/signal` | Mean signal level (dBFS) and signal-to-noise ratio (dB) per frequency, over the same `from`/`to` as `/timeseries`: `{bucket_seconds, metrics:[<freq>…], freqs[], samples, newest_ts, newest_age_sec, signal:[[ts…],[avg…],…], snr:[[ts…],[avg…],…]}`. `metrics` names the columns after `ts` in both arrays; empty buckets are `null`. Only dumpvdl2 reports signal levels: on a vdlm2dec feed all arrays are empty and the charts stay hidden. |
| GET | `/api/vdl2/active` | `{icao_hex[], count}` — airframes that transmitted ACARS in the last `minutes` (default 10, 1–120). Map "transmitting now" badge. |
| GET | `/api/vdl2/positions` | Positions reported in messages of the last `minutes` (default 60, 1–1440), at most 2000: `{points[], count}`, see [position points](#position-points). |
| GET | `/api/vdl2/positions/{icao_hex}` | The same for one aircraft between `since` and `until` (both required, at most 48 h apart, otherwise 422), oldest first; if there are more than 2000, the newest are kept. An invalid address returns 404. Not cached. |
| GET | `/api/vdl2/oooi/{icao_hex}` | Block times (Out, Off, On, In) and the reported route for the flight between `since` and `until`: `{dep, arr, dsta, has_oooi, route?}`, see [block times and route](#block-times-and-route). |

### Message rows

- `sublabel` and `mfi`: the H1 sublabel and message function id. dumpvdl2 only, otherwise `null`.
- `more`: 1 for an earlier block of a multi-block ACARS message, 0 for the last or only block, `null` for other messages and under vdlm2dec.
- `superseded`: 1 when a later block repeats the text of this row in full. Such rows are left out unless `fragments=true`.
- `filed_route`: only when the body contains a route (`#M1BPOS` and Teledyne `RTE …` messages). `{dep, arr}`, plus `company_route` if present; `sid`, `star` and `approach` come from `#M1BPOS` only.

### VDL2 statistics

- All counts are received frames, including partial and superseded blocks.
- `top_airlines` gives airline names where the core database knows the code. `hourly` has one count per hour for the last 24 h.
- `ground_stations`: the 30 busiest over the last 24 h, `[{toaddr, freq, frames, aircraft, snr_db}]`. `snr_db` is `null` without signal data. Messages from aircraft only, dumpvdl2 only.
- `flights_overlap_pct`: the share of the last 24 hours' flights that also sent VDL2 messages; `null` when `vdl2.db` cannot be joined.
- On a new database the first full answer can take minutes (2–4 on a Raspberry Pi 4 with a USB disk), until the ingest service has built two indexes, see [Operations](operations.md#vdl2--acars-ingest).

### Position points

Each point is `{lat, lon, icao_hex, ts, label, precise, source}`, plus these fields when the source reports them: `alt` (ft), `temp_c`, `wind_dir` (degrees), `wind_kt`, and for ADS-C `track` (degrees), `gs` (kt) and `vs` (ft/min).

| `source` | Comes from | `precise` |
|---|---|---|
| `label` | Message bodies of labels 10, 12, 13, 14, 15, 16, 17, 18, 27, 2F, 2P, 33, 38, 41, 43, 80, 83 and B0 | `true` |
| `m1bpos` | `#M1BPOS` reports | `true` |
| `59g` | LOT `59,G` telemetry | `true` |
| `h1-abs`, `h1-cf`, `h1-pos` | H1 position reports: `ABS`/`EB0`/`SB0`, `FDE`/`MM` and `(POS-` | `true` |
| `adsc` | ADS-C basic reports (label B6) | `true` |
| `xid` | Link-layer frames, about 0.1° | `false` |

A precise fix is good to about 0.001°. Each format has its own parser, and a body that does not fit it gives no point. Superseded blocks are ignored.

`ts` is the time of the fix where the message contains one (`h1-*` and label 83 `PR` reports), otherwise the time of reception. One `ABS` report contains several fixes, so one message can give several points. A fix outside the requested window is dropped.

### Block times and route

`dep` and `arr` are the latest departure and arrival events, with times as `HHMM` text. They come from ACARS bodies with DEP/ARR fields or, without those, from Q-series reports (QP, QQ, QR, QS). `dsta` is the reported destination.

`route` is `{dep_icao, dest_icao, flight, source}` and is left out when no message reports a route. If several do, the first source in this list wins, and within it the newest message:

1. `cm`: the aircraft's own ATN Context-Management logon
2. `label26`: Air France
3. `label20`: KLM `RST` reports
4. `label49`: airline movement reports
5. `r64`, `abs`, `b44`, `fst01`: the header of four other report types (dumpvdl2 only)

The route also fills a missing airport in `dep` or `arr`, and a missing `dsta`.

## Enrichment

| Method | Path | Description |
|---|---|---|
| GET | `/api/airlines/{prefix}/flights` | All flights by airline ICAO prefix (e.g. `LOT`), newest first. Paginate with `limit` (default `RSBS_PAGE_SIZE`, max `RSBS_MAX_PAGE_SIZE`) and `offset` (≤ 500000). |
| GET | `/api/types/{type}/flights` | All flights by aircraft type (e.g. `B738`), newest first. Paginate with `limit` (default `RSBS_PAGE_SIZE`, max `RSBS_MAX_PAGE_SIZE`) and `offset` (≤ 500000). |

## System

| Method | Path | Description |
|---|---|---|
| GET | `/api/health` | Liveness probe (DB ping). Always HTTP 200: check `status`, which is `ok` or `degraded`. Includes a `vdl2` block: `{enabled, available, schema_version, fts, newest_ts, newest_age_sec, attach_available}` (available=false / fields omitted when the feature is off or vdl2.db is unreachable). |
| GET | `/api/metrics` | Receiver metrics time-series, columnar: `{bucket_seconds, metrics[], data:[[ts…],[metric1…],…]}`. `from`/`to` (Unix epoch within ±10¹⁰; default last 24 h to now; `from > to` or out of range → 422). `metrics`: comma-separated `receiver_stats` column names (default `signal,noise`; duplicates are dropped; unknown names or a `metrics` string over 2048 characters → 400). Auto-downsamples by span: raw rows ≤ 24 h, then 300 s buckets ≤ 7 d, 900 s ≤ 30 d, 3600 s ≤ 90 d, 14400 s beyond (`bucket_seconds` = 0 for raw). In a bucket, gauges such as `signal`, `noise` and `cpu_*` are averaged, `peak_signal`, `strong_signals` and `max_distance_m` take the maximum, and counters are summed. |
| GET | `/api/metrics/health` | 9 rule-based and baseline-aware health checks over `receiver_stats`: `{overall, as_of, checks[{name, severity, message, value, threshold}]}`. `severity` is `ok`, `info`, `warn` or `critical`. Cached 60 s. |
| GET | `/api/settings` | Read-only runtime settings: a curated, flat dict of the tunables the Settings page shows (receiver, collector, database, enrichment, metrics, health, UI incl. `map_history_hours`/`time_format`/`page_size`, Telegram, VDL2) — not every `RSBS_*` variable. Secrets and filesystem paths are masked. A `_metadata` block gives `{env_var, default, customized}` per key. |
| GET | `/api/feeders` | Status of the feed clients: `{feeders[], has_feeders}`, each with `name`, `unit`, `systemd`, `overall`, `details` and, if a port is configured, `port_status`. Cached 10 s. |

## SPA routes

All paths below are handled by the React SPA at the catch-all; FastAPI API routes registered above take precedence.

| External URL | Page |
|---|---|
| `/stats/` | Statistics |
| `/stats/history` | Flight history with filters. Accepts the flight filters as URL params, including `from`/`to` (Unix epoch seconds, exact half-open window; they take priority over `date_from`/`date_to`) |
| `/stats/flight/{id}` | Flight detail |
| `/stats/aircraft/{icao}` | Per-aircraft history + Watch toggle |
| `/stats/gallery` | Flagged aircraft gallery |
| `/stats/watchlist` | Watchlist CRUD |
| `/stats/feeders` | Feeder status |
| `/stats/metrics` | Metrics charts + health banner |
| `/stats/settings` | Runtime settings (read-only) |
| `/stats/map` | Live map + rewind + heatmap + coverage |
| `/stats/vdl2` | VDL2 / ACARS messages (shows a disabled notice unless `RSBS_VDL2_ENABLED`) |
| `/stats/live` | 302 → `/stats/map` |
| `/stats/v2/*` | 301 → `/stats/*` (back-compat) |

Two more non-API routes: `/stats/favicon.svg` (served by FastAPI, as top-level files of Vite's `public/` land outside the `/assets` mount) and the app root `/`, which the SPA catch-all also matches (externally `/stats/`, or `/` when `RSBS_ROOT_PATH` is empty).

## Database schema

Current schema version: **6** (stored in the internal `schema_version` table). The collector and the web server both create a missing schema and apply fast additions when they start. Only the collector runs slow migrations, in the background. Version 6 stores `positions` columns as scaled integers (see the table below); pre-v6 databases are rebuilt once by `scripts/migrate_v6.py`, which `update.sh` runs automatically with the services stopped.

| Table | Purpose |
|---|---|
| `flights` | One row per flight: ICAO, callsign, reg, type, timestamps, aggregates (max alt, max speed, max distance, ADS-B/MLAT position counts, origin/dest ICAO) |
| `positions` | Raw position samples, stored as scaled integers since v6: lat/lon ×10⁵ (~1 m), ground speed/track/RSSI ×10 (0.1 kt / 0.1° / 0.1 dB), altitudes and climb rate plain integers, source type as a small integer code. The API decodes everything back to floats and the `source_type` string — response payloads are identical to v5. |
| `grid_daily` | Daily heatmap rollup: position count `w` per `(scale, day, lat_b, lon_b)` grid cell. Two scales: `100` (0.01° cells, pruned after `RSBS_GRID_FINE_RETENTION_DAYS`) and `10` (0.1° cells, kept forever). Maintained by the collector inside the poll transaction; backfilled once from history on first run. Counts only kept flights: a new flight's fixes enter once it has `RSBS_MIN_POSITIONS` positions. |
| `coverage_daily` | Daily coverage rollup: max detection range (nm) per `(day, bearing_b)` — 1° bearing buckets, kept forever. Same maintenance as `grid_daily`. Counts only kept flights (same rule as `grid_daily`). |
| `active_flights` | Currently open flights — persists collector state across restarts |
| `aircraft_db` | Aircraft metadata from tar1090-db (~620k rows) |
| `airlines` | Airline names from OpenFlights |
| `airports` | Airport metadata from adsbdb.com |
| `callsign_routes` | Route cache: callsign → origin/dest airport |
| `photos` | Cached aircraft photo URLs (kept `RSBS_PHOTO_CACHE_DAYS`, default 30 days) |
| `type_photos` | Cached representative photo per aircraft type code |
| `watchlist` | User-defined watchlist entries |
| `adsbx_overrides` | airplanes.live-confirmed flags |
| `receiver_stats` | Receiver metrics time-series (44 columns; opt-in) |
| `meta` | Internal: generic key/value store (rollup readiness flag + backfill watermark) |
| `schema_version` | Internal: one row per applied schema version (`version`, `applied_at`); latest is 6 |

After the one-time rollup backfill completes, the `positions` table carries
exactly two indexes: `idx_positions_flight_ts` (per-flight timelines) and
`idx_positions_ts` (windowed raw scans, e.g. the 24h map paths). The legacy
ts-composite indexes that served whole-history heatmap/coverage scans are
dropped — those queries read `grid_daily`/`coverage_daily` instead.

### VDL2 database

VDL2 messages live in a separate file (`RSBS_VDL2_DB_PATH`, default `vdl2.db`) with its own schema version (`PRAGMA user_version`). It has one table, `vdl2_messages`, and a full-text index, `vdl2_fts`. The ingest service creates it; new columns are added when the file is opened.

| Column | Notes |
|---|---|
| `label` | The 2-character ACARS label, or `CPDLC` / `CM` for ATN controller–pilot messages and logons |
| `sig_level`, `noise_level` | dBFS per frame; dumpvdl2 only |
| `sublabel`, `mfi` | H1 sublabel and message function id, which dumpvdl2 removes from the body; dumpvdl2 only |
| `more`, `superseded` | Multi-block messages, see [message rows](#message-rows) |
| `lat`, `lon`, `alt`, `dsta` | Also filled from link-layer (XID) frames under dumpvdl2 |
| `raw` | The decoder's original JSON |

Rows stored before 2.28.0 get the newer columns from a one-time script, see [Operations](operations.md#one-time-backfill). The Stats card needs two larger indexes, `idx_vdl2_label_icao` and `idx_vdl2_flight`, which the ingest service builds in the background after its first start.
