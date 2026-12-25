# API Reference

The web server exposes a JSON API at `http://YOUR_PI_IP/stats/api/`.

## Flights

| Method | Path | Description |
|---|---|---|
| GET | `/api/flights` | Flight list. Filters: `from`/`to` (Unix epoch, preferred — browser-local midnight), `date`, `date_from`/`date_to` (YYYY-MM-DD receiver local time, backward compat), `icao`, `callsign`, `registration`, `aircraft_type`, `source` (`adsb`/`mlat`/`mixed`/`other`), `flags` (`military`/`interesting`/`anonymous`), `squawk`, `origin` / `dest` (4-character ICAO airport code of the departure / destination, from route enrichment), `airport` (either end; an invalid code returns 400). A malformed or out-of-range `date`/`date_from`/`date_to` returns 400; `from`/`to` outside ±10¹⁰ return 422; `date` and `date_to` end at the next local midnight, so DST days of 23 or 25 hours are exact. Sort with `sort_by` (`first_seen` (default), `icao_hex`, `callsign`, `registration`, `aircraft_type`, `primary_source`, `duration_sec`, `max_alt_baro`, `max_gs`, `max_distance_nm`, `total_positions`, `origin_icao`, `dest_icao`; unknown values fall back to `first_seen`) and `sort_dir` (`asc`, otherwise `desc`). Paginate with `limit` (default `RSBS_PAGE_SIZE`, max `RSBS_MAX_PAGE_SIZE` = 500) and `offset` (≤ 500000); returns `{total, limit, offset, flights}`. **When `RSBS_VDL2_ENABLED` (and `vdl2.db` is attachable), each row gains `has_acars` (0/1) and `has_acars=true` filters to flights with ACARS in their window; absent/ignored otherwise.** |
| GET | `/api/flights/export.csv` | CSV export of the flight list. Same filters and `sort_by`/`sort_dir` as above, including `has_acars=true` (honoured like `/api/flights`: applied only when `vdl2.db` is attachable, otherwise ignored; the CSV has no `has_acars` column), no `limit`/`offset`; capped at `RSBS_MAX_EXPORT` rows (default 50000), streamed. A text cell that starts with `=`, `+`, `-`, `@`, a tab or a line break gets a leading `'`, so that a spreadsheet does not run it as a formula. The download is named `flights_YYYY-MM-DD.csv` (the normalised `date`) or `flights.csv`. |
| GET | `/api/flights/{id}` | Flight detail (metadata + other flights by the same aircraft). The raw position timeline is **not** embedded by default — `positions` is an empty list. Pass `?include_positions=true` to embed the full list (the SPA instead uses the two endpoints below). Also returns the configured `receiver_lat` / `receiver_lon`. On this and the three `/api/flights/{id}/…` routes below, an `id` below 1 or above the SQLite integer range returns 422; an unknown `id` returns 404. |
| GET | `/api/flights/{id}/positions` | Paginated raw positions for the inspection table. `limit` (default 1000, max 2000), `offset`. Returns `{total, limit, offset, positions}`. |
| GET | `/api/flights/{id}/positions/chart` | LTTB-downsampled positions for chart/map rendering. `target` (default 500, max 2000). Returns `{total, target, positions}`. |
| GET | `/api/flights/{id}/photo` | Aircraft photo via 6-step ladder: specific-ICAO cache → type cache → DB join → Planespotters/airport-data/hexdb fetch → type probe → Wikipedia. `is_type_photo: bool` in response. |

## Aircraft

| Method | Path | Description |
|---|---|---|
| GET | `/api/aircraft/{icao}/flights` | All flights by ICAO hex. Same `sort_by` keys as `/api/flights` (default `first_seen`) and `sort_dir`; paginate with `limit` (default `RSBS_PAGE_SIZE`, max `RSBS_MAX_PAGE_SIZE`) and `offset` (≤ 500000). The response includes `aircraft_info` (registration, type_code, type_desc and flags, merged as in the flight list: latest flight row, then aircraft_db, then adsbx_overrides; flags include the query-time anonymous bit), plus aggregates and country. Wherever a `type_desc` appears (flight rows, stats, gallery, `aircraft_info`) it describes the returned type code: in lists and stats it is `""` when no source describes that code; `aircraft_info` falls back to any aircraft_db description of the code. |
| GET | `/api/aircraft/{icao}/photo` | Aircraft photo — same 6-step ladder; `is_type_photo: true` when serving a type-level fallback. Returns `null` without any upstream lookup (and without caching anything) for an ICAO with no flight and no `adsbx_overrides` row, i.e. one that neither this receiver has seen nor airplanes.live has reported near it. |
| GET | `/api/aircraft/flagged` | Flagged aircraft (military / interesting / anonymous). `flags=military\|interesting\|anonymous` to filter one kind. Sort with `sort_by` (`last_seen` (default), `first_seen`, `flight_count`, `registration`, `aircraft_type`) and `sort_dir` (`asc`, otherwise `desc`); paginate with `limit` (default `RSBS_PAGE_SIZE`, max `RSBS_MAX_PAGE_SIZE`) and `offset` (≤ 500000). Aircraft with the same sort value are ordered by ICAO address. Cached 60 s. At most one uncached request computes at a time and four wait (up to 20 s); others get **503** with `Retry-After`. A request over 50 s gets **504**. |

## Statistics

| Method | Path | Description |
|---|---|---|
| GET | `/api/stats` | Aggregate stats: summaries, hourly/daily breakdowns (the hourly, weekday-heatmap and daily-unique buckets are in receiver local time), top routes/airports/types/airlines, furthest aircraft. Optional `from`/`to` (Unix epoch, half-open `[from, to)`, within ±10¹⁰, else 422) restrict it to a window; with neither it is the all-time payload. `daily_unique_aircraft` rows are `{day, unique_aircraft, flights, positions}`. Cached 2 h (the all-time payload is prewarmed; each distinct `from`/`to` window is cached under its own key). The `lifetime` totals of a window come from the cached all-time payload when there is one, so they can be a few hours old (4 h at most). At most one uncached request computes at a time and four wait (up to 20 s); others get **503** with `Retry-After`. A request over 50 s gets **504**. |
| GET | `/api/stats/records` | All-time personal records: furthest, fastest, highest, longest |
| GET | `/api/stats/polar` | Max detection range per azimuth bucket (default 10°, 36 buckets) |
| GET | `/api/dates` | Per-day flight counts (receiver local time) for the most recent 365 days with flights, newest first. Cached 600 s. |

## Map

| Method | Path | Description |
|---|---|---|
| GET | `/api/live` | Currently tracked aircraft (used by nav badge). Lists only flights whose latest position is within `RSBS_FLIGHT_GAP` (default 1800 s), so rows frozen while the collector is stopped are hidden. `last_seen` and `seconds_ago` use the latest position, not the time the flight opened, and the list is ordered by that. |
| GET | `/api/map/snapshot` | Aircraft snapshot at a given timestamp — powers live map and rewind. `at` (Unix epoch; default now = live mode) must not be more than 60 s in the future nor older than `RSBS_MAP_HISTORY_HOURS` (default 24, min 1) by more than 60 s, else 400 (a negative value or one above 10¹⁰ → 422). `trail` = trail positions per aircraft (default 10, capped at 50; `0` disables). |
| GET | `/api/map/heatmap` | Position density grid for heatmap overlay. `window`: `24h`/`7d`/`30d`/`all` (default `7d`; any other value → 400). GZip-compressed; per-window cache (5 min–6 h). `7d`/`30d`/`all` are served from the daily rollup tables and are UTC-day-quantized (last N full days + today-so-far); `24h` is an exact rolling window over raw positions. `points` are `[lat, lon, weight]`; `24h`/`7d` use 0.01° cells, `30d`/`all` 0.1° cells, and every window scales weights against its densest 0.1° cell (= 10), so a 0.1° point carries the same heat as the 0.01° points it replaces. |
| GET | `/api/map/basemap` | Basemap raster tile URL templates for the SPA map: `{"tiles": [...], "keyed": bool}`. With `RSBS_CARTO_API_KEY` set, one keyed `https://basemaps.cartocdn.com/rastertiles/dark_all/{z}/{x}/{y}.png?key=…` URL; otherwise the four legacy keyless `{a-d}.basemaps.cartocdn.com/dark_all` URLs. `Cache-Control: private`. |
| GET | `/api/map/coverage` | Receiver coverage polygon. `window`: `24h`/`7d`/`30d`/`all` (default `7d`; any other value → 400). 36-point polygon, one vertex per 10° bearing bucket. Same window semantics as the heatmap: `≥7d` from rollups, day-quantized; `24h` exact rolling. |
| GET | `/api/airspace` | Airspace GeoJSON. Cached 1 h. |

## Watchlist

| Method | Path | Description |
|---|---|---|
| GET | `/api/watchlist` | List all watchlist entries (with `airborne` flag) |
| POST | `/api/watchlist` | Add entry: `{match_type, value, label?}`; `match_type` is `icao`, `registration` or `callsign_prefix` (the value is lower-cased and shape-checked per type). Returns 201; 422 on an invalid `match_type`/`value`; 409 if the entry already exists. Requires `X-Requested-With: XMLHttpRequest`. |
| DELETE | `/api/watchlist/{id}` | Remove entry (204; 404 if unknown; 422 for an `id` below 1 or above the SQLite integer range). Requires `X-Requested-With: XMLHttpRequest`, like POST. |

The two watchlist writes are the only mutating (POST/DELETE) endpoints; everything else is read-only.

## VDL2 / ACARS (opt-in)

Registered only when `RSBS_VDL2_ENABLED` is set. Read-only; queries the separate
`vdl2.db`; typed via `schemas.Vdl2*` response models. When the feature is disabled
the routes do not exist, so every `/api/vdl2/*` request gets the same JSON `404` as
any other unmatched `/api/*` path (v2.28.2+). When enabled but `vdl2.db` can't be
opened/queried, endpoints return **503 `{"detail": "VDL2 database unavailable"}`**.
`since`/`until` are `ge=0` and a request with `until <= since` is rejected with 400.
Runtime availability is
exposed at `/api/health` → `vdl2.available` (the SPA gates surfaces on it).

| Method | Path | Description |
|---|---|---|
| GET | `/api/vdl2/messages` | Newest-first feed. Query: `limit` (≤100), `before_id` (keyset pagination), `label`, `hex` (prefix; index-served), `reg` (prefix; index-served), `since`/`until` (epoch), `q` (FTS5 full-text, `LIKE` fallback), `fragments` (bool, default `false`; `true` includes superseded block rows). Returns `{messages, next_before_id}`. Each message row carries `sublabel` and `mfi` (the H1 sublabel and message function id; dumpvdl2 only, `null` under vdlm2dec), `more` (1 for an intermediate block of a multi-block ACARS message, 0 for a final or single block, `null` off ACARS and under vdlm2dec) and `superseded` (1 when a later final block carries this row's text in full; such rows are hidden unless `fragments=true`), and may include an optional `filed_route` object (present only when the body carries a parseable route — `#M1BPOS` rows, or Teledyne `RTE …` route messages, bare or behind any H1 `#<SL>B` prefix such as `#T1B` or `#CFB`): `{dep, arr}` (always when `filed_route` is present) plus optional `company_route`; `sid`, `star` and `approach` come from `#M1BPOS` rows only. |
| GET | `/api/vdl2/messages/{icao_hex}` | All messages from one airframe (6-hex ICAO), newest-first. Accepts `since`/`until` (epoch) to scope to a flight window (used by the flight-detail ACARS panel), plus `limit`/`before_id`/`q`/`fragments` (superseded rows hidden unless `fragments=true`). Same `filed_route` shape, `sublabel`/`mfi`, `more` and `superseded` fields as above. |
| GET | `/api/vdl2/stats` | Query: `summary` (bool, default `false`); `summary=true` returns only `{total, last_hour, aircraft}` (used by the Messages tab). Full payload: `{total, last_hour, aircraft, top_labels[], top_airlines[], hourly[24], ground_stations[], flights_overlap_pct}`. `ground_stations` (full payload only, not `summary=true`) = the top 30 ground stations by frames over the last 24 h, `[{toaddr, freq, frames, aircraft, snr_db}]` grouped by `(toaddr, freq rounded to 3 decimals)`; `aircraft` = distinct airframes, `snr_db` = mean `sig_level - noise_level` (null when no row has both). Downlinks only (`avlc.src.type = Aircraft` in the stored dumpvdl2 `raw` JSON), so vdlm2dec rows, which carry no `avlc`, are not counted. `top_airlines` codes are name-resolved via the core `airlines` table (degrades to codes); `hourly` is last-24h message counts, zero-filled. `flights_overlap_pct` = % of last-24h flights also seen on VDL2 (computed on the core conn with `vdl2.db` ATTACHed read-only; `null` when the ATTACH is unavailable). Counts received frames, including partial blocks and superseded rows. Cached (~30 s); concurrent cache misses share one computation. Until the background-built indexes exist (see the schema note below) a cold full computation took 2–4 minutes on a Raspberry Pi 4 (USB disk). |
| GET | `/api/vdl2/timeseries` | Bucketed reception series for the Metrics charts over `from`/`to` (epoch). Columnar like `/api/metrics`: `{bucket_seconds, metrics:["rate", <freq>…], freqs[], total, newest_ts, newest_age_sec, data:[[ts…],[rate…],…]}`. Series are msgs/min and count received frames, including partial blocks; buckets coarsen with span (60→14400 s, min 60 s); top-6 frequencies by volume; zero-filled. `from`/`to` default to the last 24 h when absent (`to` defaults to now, `from` to `to` − 24 h); `to <= from` → 400. Window capped at ~366 days (400 if exceeded). Message rate/frequency only — per-channel **signal level** is the separate `/api/vdl2/signal` endpoint. |
| GET | `/api/vdl2/signal` | Per-frequency **signal level (dBFS)** and **SNR (dB)** for the Metrics page's two per-channel charts, over `from`/`to`. Columnar: `{bucket_seconds, metrics:[<freq>…], freqs[], samples, newest_ts, newest_age_sec, signal:[[ts…],[avg_sig…],…], snr:[[ts…],[avg_snr…],…]}` (`metrics` indexes both matrices; column 0 is ts; **empty buckets are `null`**, not 0). SNR = `avg(sig_level − noise_level)`. **dumpvdl2-only** — vdlm2dec emits no signal field, so a vdlm2dec feed returns empty `metrics`/`signal`/`snr` and the charts self-hide. Same default window (last 24 h), `to <= from` check and window cap as `/timeseries`. |
| GET | `/api/vdl2/active` | `{icao_hex[], count}` — airframes that transmitted ACARS in the last `minutes` (default 10, 1–120). Map "transmitting now" badge. |
| GET | `/api/vdl2/positions` | `{points[], count}` of `{lat, lon, icao_hex, ts, label, precise, source}` from the last `minutes` (default 60, 1–1440), plus optional `alt` (ft), `temp_c`, `wind_dir` (deg), `wind_kt` on the sources that report them, and `track` (true track, deg), `gs` (ground speed, kt), `vs` (vertical speed, ft/min) on ADS-C points whose report carries an `earth_ref_data` tag (a field that fails its range check is left out; all absent otherwise). Superseded block rows are ignored. Precise (~0.001°) fixes (`precise: true`) come from **bodies** of labels 16 (AUTPOS), 10, 13, 18, 27, 33, 12, 43, 41, 2P (label-16 style), 17 (Wizz Air), 38 (Finnair), 2F, 14, B0 (FANS AFN logon), 83 (`PR` ddmm.m and `HAAB,ESSA,…` decimal forms), 15 (`FST01` dep/arr + lat/lon), 80 (`POSRPT` `/POS`), LOT `59,G` telemetry and `#M1BPOS` ddmmm bodies, plus ADS-C basic reports (label B6, read from `raw`) and **H1 position reports** (`sublabel DF`: `ABS`/`EB0`/`SB0` multi-fix reports in a CSV (with `alt`, `temp_c`, `wind_dir`, `wind_kt`) or fixed-width (with `alt`) dialect and `(POS-` reports; `sublabel CF`: `FDE`/`MM` reports). `source` is one of `label` (all label-parsed bodies), `m1bpos`, `59g`, `adsc`, `xid` (coarse), `h1-abs`, `h1-cf`, `h1-pos`. **One message can yield several points**: an ABS report carries one fix per line, so a message id may appear as multiple points with distinct `ts`. For `h1-*` and label-83 `PR` points, `ts` is the fix's own embedded time (resolved against the receive time), not the receive time; fixes whose own time falls outside the `minutes` window (or more than 10 min in the future) are dropped. Each label/prefix is parsed only by its own format parser; coarse (~0.1°) VDL2 XID link-frame fixes from the lat/lon columns are the fallback (`precise: false`, `source: "xid"`). Both decoders produce XID points; dumpvdl2 `#M1BPOS` rows are matched via `sublabel`. Sparse on an H1-dominated feed. Capped at 2000 points. |
| GET | `/api/vdl2/positions/{icao_hex}` | Per-flight route overlay: the positions of ONE airframe (6-hex ICAO; invalid → 404) over `since`/`until` (both required epoch seconds, `0 ≤ x ≤ 10^10`; `until <= since` or a window longer than 48 h → 422, missing/non-integer params → 422). Same sources, merge rules and point shape as `/api/vdl2/positions` (`{points[], count}`, multi-fix ABS messages yield several points); every point's own `ts` (the embedded fix time where the format has one, else the receive time) lies in `[since, until]`. Sorted **oldest first** and capped at 2000 points (the newest are kept when more exist). Candidate queries are scoped by `icao_hex` + a receive-time window around the flight (index `idx_vdl2_icao`). Not cached. |
| GET | `/api/vdl2/oooi/{icao_hex}` | OOOI block-time summary for a flight window (`since`/`until`). `{dep, arr, dsta, has_oooi}` — latest DEP + ARR parsed from slash-TEI ACARS **bodies**, or synthesized from Q-series QP/QQ/QR/QS (Out/Off/On/In) compact reports; airline-defined label-49 movement reports fill route gaps and the `dsta` fallback. Times are raw HHMM strings. Optional `route: {dep_icao, dest_icao, flight, source}` (omitted when absent): the route from the aircraft's ATN Context-Management logon (`source: "cm"`, from the `CM` rows), else an Air France label-26 report (`"label26"`), else a KLM label-20 `RST` report (`"label20"`), else a label-49 report (`"label49"`). Below those, four ACARS city-pair formats (dumpvdl2 only; `h1route`): an H1/`T8` `R64` report (`"r64"`), the header of an H1/`DF` `ABS`/`EB0`/`SB0` report (`"abs"`), an H1/`DF` `B44` report (`"b44"`) and a label-15 `FST01` report (`"fst01"`). Precedence is `cm > label26 > label20 > label49 > r64 > abs > b44 > fst01`; the newest matching row per source is used. Superseded block rows are ignored. The route also fills a missing dep/dest and the `dsta` fallback. |

## Enrichment

| Method | Path | Description |
|---|---|---|
| GET | `/api/airlines/{prefix}/flights` | All flights by airline ICAO prefix (e.g. `LOT`), newest first. Paginate with `limit` (default `RSBS_PAGE_SIZE`, max `RSBS_MAX_PAGE_SIZE`) and `offset` (≤ 500000). |
| GET | `/api/types/{type}/flights` | All flights by aircraft type (e.g. `B738`), newest first. Paginate with `limit` (default `RSBS_PAGE_SIZE`, max `RSBS_MAX_PAGE_SIZE`) and `offset` (≤ 500000). |

## System

| Method | Path | Description |
|---|---|---|
| GET | `/api/health` | Liveness probe (DB ping). Includes a `vdl2` block: `{enabled, available, schema_version, fts, newest_ts, newest_age_sec, attach_available}` (available=false / fields omitted when the feature is off or vdl2.db is unreachable). |
| GET | `/api/metrics` | Receiver metrics time-series, columnar: `{bucket_seconds, metrics[], data:[[ts…],[metric1…],…]}`. `from`/`to` (Unix epoch within ±10¹⁰; default last 24 h to now; `from > to` or out of range → 422). `metrics`: comma-separated `receiver_stats` column names (default `signal,noise`; duplicates are dropped; unknown names, more distinct names than there are columns, or a `metrics` string over 2048 chars → 400). Auto-downsamples by span: raw rows ≤ 24 h, then 300 s buckets ≤ 7 d, 900 s ≤ 30 d, 3600 s ≤ 90 d, 14400 s beyond (`bucket_seconds` = 0 for raw). |
| GET | `/api/metrics/health` | 9 rule-based and baseline-aware health checks over `receiver_stats`. Cached 60 s. |
| GET | `/api/settings` | Read-only runtime settings: a curated, flat dict of the tunables the Settings page shows (receiver, collector, database, enrichment, metrics, health, UI incl. `map_history_hours`/`time_format`/`page_size`, Telegram, VDL2) — not every `RSBS_*` variable. Secrets and filesystem paths are masked. A `_metadata` block gives `{env_var, default, customized}` per key. |
| GET | `/api/feeders` | Feeder service status + log/Mode-S details |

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

Current schema version: **6** (stored in the internal `schema_version` table). The collector owns full schema creation and slow background migrations; the web server applies only fast `_migrate()` additions. Version 6 stores `positions` columns as scaled integers (see the table below); pre-v6 databases are rebuilt once by `scripts/migrate_v6.py`, which `update.sh` runs automatically with the services stopped.

> The opt-in VDL2 feature uses a **separate** database (`RSBS_VDL2_DB_PATH`, default `vdl2.db`) with its own `PRAGMA user_version` schema (table `vdl2_messages` + FTS5 `vdl2_fts`). It is independent of the version-6 core schema below and is never created or migrated unless `RSBS_VDL2_ENABLED` is set. `vdl2_messages` carries optional `sig_level` / `noise_level` columns (per-frame dBFS; populated only by the `dumpvdl2` decoder, `NULL` under `vdlm2dec`) — added to existing DBs idempotently on open, so capture is forward-only. Also `sublabel` / `mfi` (the H1 sublabel and message function id that libacars strips from the dumpvdl2 body; `NULL` under `vdlm2dec`), and `more` / `superseded` (multi-block ACARS: `more` = 1 on an intermediate block, `superseded` = 1 when a later final block carries the row's text; both `NULL` off ACARS and under `vdlm2dec`). Rows stored before 2.28.0 get these from the backfill, and `superseded` is only set once it has run. Under dumpvdl2, XID frames fill `lat` / `lon` / `alt` (from `ac_location`) and `dsta` (from `dst_airport`). Rows stored before 2.26.0 are filled in by a one-shot backfill, `scripts/backfill_vdl2_dumpvdl2.py` (fills only NULL columns from the stored `raw` JSON; idempotent; see [Operations](operations.md#vdl2--acars-ingest)). `label` is the 2-char ACARS label, or `CPDLC` / `CM` for ATN controller–pilot and Context-Management (logon) frames (dumpvdl2 only). Besides the per-column lookups (`idx_vdl2_ts`, `idx_vdl2_icao`, `idx_vdl2_label_id`, `idx_vdl2_icao_id`, `idx_vdl2_reg_id`), the feed and map queries use `idx_vdl2_label_ts_id` (label + time) and the partial `idx_vdl2_pos_ts_id` (rows with a position); all are created idempotently on open. Two further indexes for the Stats card's top-labels and top-airlines aggregates, `idx_vdl2_label_icao` (`label`, `icao_hex`) and `idx_vdl2_flight` (`flight`), are built by the ingest service's prune thread right after its startup prune (a full-table pass, so never on the web or startup path); until they exist the stats aggregates read the whole table, which took 2–4 minutes on a cold cache on a Raspberry Pi 4 (USB disk). The feed's `hex` filter uses an exact match for a full 6-character hex and a prefix range for a shorter one; the `reg` filter uses a case-insensitive prefix match.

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
| `photos` | Cached aircraft photo URLs (TTL 30 days) |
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
