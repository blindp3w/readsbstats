# Integrations

## Telegram notifications

### Setup

1. Create a bot via [@BotFather](https://t.me/BotFather) and copy the token.
2. Get your chat ID: message the bot, then open `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy `result[0].message.chat.id`. It must be a number (negative for a group); with a `@channelname` notifications stay off.
3. Set the variables in the settings file, `/etc/readsbstats/readsbstats.env` (see [Configuration](configuration.md)):

```ini
RSBS_TELEGRAM_TOKEN=123456:ABCdef...
RSBS_TELEGRAM_CHAT_ID=987654321
RSBS_SUMMARY_TIME=21:00
RSBS_TELEGRAM_UNITS=metric
RSBS_TELEGRAM_BASE_URL=http://your-pi.local/stats
```

4. Restart the services so they pick the file up:

```bash
sudo systemctl restart readsbstats-collector readsbstats-web
```

Do not put the token in a `systemctl edit` drop-in: the failure alerts read only the settings file.

Notifications are disabled when the token or chat ID is not set — fully opt-in.

### What gets sent

- **Military aircraft** — only on the first flight of that aircraft in the database; includes a photo (specific aircraft photo, or type-level fallback with a caption note).
- **Interesting aircraft** — same (government, VIP, air ambulance, special mission per tar1090-db); mutually exclusive with military.
- **Anonymous aircraft (non-ICAO hex)** — likewise only on the first flight. Fires when the 24-bit Mode-S address falls outside every ICAO state-allocated block. Mute with `RSBS_TELEGRAM_ANONYMOUS_ALERT=0`.
- **Watchlist hits** — once per flight, as soon as a watched aircraft is recognised (at once if it is already in view when you add it); includes photo. ICAO address and registration must match exactly, a callsign prefix matches the start of the callsign; case and surrounding spaces are ignored on both sides. Entries that can never match (for example an empty callsign prefix stored by an old version) are skipped, with one warning in the collector log per entry.
- **Emergency squawk** — once per flight when squawk 7500, 7600, or 7700 is detected.
- **Daily summary** — at `RSBS_SUMMARY_TIME` local time (`off` or an empty value disables it): total flights, unique aircraft, military/interesting/anonymous counts, emergency squawks, furthest/fastest/highest/longest aircraft, busiest hour.
- **Problems with readsbstats itself** — recording stopped, low disk space, failed integrity check, see [Operations → Service alerts](operations.md#service-alerts).

Precedence: military > interesting > anonymous — each flight surfaces under exactly one kind.

### Interactive bot commands

The bot only responds to the configured `RSBS_TELEGRAM_CHAT_ID`.

- `/summary` — on-demand daily summary
- `/status` — today's flight count and the open flights (up to 10 listed). A flight stays open for `RSBS_FLIGHT_GAP` (default 30 minutes) after the last signal, so some of these aircraft may already be gone
- `/watchlist` — show the watchlist entries
- `/watch <icao|reg>` — add an aircraft to the watchlist (a 6-hex value is stored as an ICAO address, anything else as a registration)
- `/unwatch <icao|reg>` — remove an entry (also removes `callsign_prefix` entries added via the web UI)
- `/help` (or `/start`) — list available commands

### Service failure alert

`notify-telegram@.service` fires automatically via systemd `OnFailure=` when a readsbstats service fails: the collector, the web server, VDL2 ingest, the MCP server, the weekly database update or an integrity check. It fires on every failed run, also when systemd restarts the service, so a crash loop sends about five messages before systemd gives up. If Telegram cannot be reached, it tries again for about 20 minutes. The alert includes the first 30 lines of `systemctl status`. Reads `RSBS_TELEGRAM_TOKEN` / `RSBS_TELEGRAM_CHAT_ID` from `/etc/readsbstats/readsbstats.env`; without them the alert is not sent.

### Photo delivery

Photos are downloaded locally and uploaded via `multipart/form-data` to Telegram's `sendPhoto` API — direct hotlinks from Telegram's bot servers are blocked by Planespotters and other sources. Only HTTPS URLs on the known photo hosts are downloaded; a photo from any other host is replaced by a text-only alert. Set `RSBS_TELEGRAM_PHOTOS=0` to disable photo enrichment entirely.

---

## Ghost position filtering

ADS-B receivers occasionally decode "ghost" positions — phantom ICAO address collisions or spoofing artefacts that place an aircraft thousands of nautical miles away for a single sample.

**Real-time filter (collector):** Any position whose implied ground speed from the previous accepted position exceeds `RSBS_MAX_SPEED_KTS` (default 2000 kts) is dropped before it reaches the database.

**Recommended readsb settings:**

```
--json-reliable 2
--position-persistence 4
```

**One-time historical cleanup:**

The receiver location is required (`--lat`/`--lon`, or both `RSBS_LAT` and `RSBS_LON` in the environment): a hand-run script does not read `/etc/readsbstats/readsbstats.env`, and the code default is only an example location that would corrupt `max_distance_nm`. Run it as the service user with the data directory of your install (`RSBS_DATA_DIR` must match it, otherwise the script opens the code-default path):

```bash
# Dry-run
sudo -u readsbstats env RSBS_DATA_DIR=/var/lib/readsbstats \
  /opt/readsbstats/venv/bin/python /opt/readsbstats/scripts/purge_ghosts.py --lat <lat> --lon <lon>

# Apply
sudo -u readsbstats env RSBS_DATA_DIR=/var/lib/readsbstats \
  /opt/readsbstats/venv/bin/python /opt/readsbstats/scripts/purge_ghosts.py --lat <lat> --lon <lon> --apply
```

Options: `--db PATH`, `--max-speed N`. `--apply` writes the changes (after an automatic `VACUUM INTO` snapshot; `--i-have-a-backup` skips it).

For every affected flight the script deletes the ghost positions and recomputes the flight's aggregates from the surviving positions: `max_distance_nm` / bearing, position counts, `primary_source`, the lat/lon bounding box, `max_alt_baro`, `max_gs`, RSSI range and `last_seen`. Two limits: flights still open (listed as active in the dry-run) are skipped, because the collector owns them, so re-run once they close; and the permanent `coverage_daily` rollup (and the `grid_daily` heatmap rollup) is not rewritten, so it keeps whatever the ghosts contributed until you run [`rebuild_rollups.py --include-backfilled`](#rebuilding-the-rollups).

---

## Rebuilding the rollups

`scripts/rebuild_rollups.py` recomputes the daily heatmap and coverage rollups (`grid_daily`, `coverage_daily`) from `positions`, one UTC day at a time, for every day whose stored rollups differ from the positions. Use it with `--include-backfilled` after `purge_ghosts.py --apply`, which does not rewrite the rollups, and to repair days that were built before stub flights were kept out of them (see [ADR-0014](decisions/0014-daily-rollups-replace-duckdb.md)).

The receiver location is required: pass `--lat` and `--lon`, or set both `RSBS_LAT` and `RSBS_LON` in the environment.

```bash
# Dry run (read-only, the default)
sudo -u readsbstats env RSBS_DATA_DIR=<data dir> \
  /opt/readsbstats/venv/bin/python /opt/readsbstats/scripts/rebuild_rollups.py --lat <lat> --lon <lon>

# Apply
sudo -u readsbstats env RSBS_DATA_DIR=<data dir> \
  /opt/readsbstats/venv/bin/python /opt/readsbstats/scripts/rebuild_rollups.py --lat <lat> --lon <lon> --apply
```

Options: `--db PATH`, `--since YYYY-MM-DD` and `--until YYYY-MM-DD` (clamped to the safe range below), `--include-backfilled`. The safety bounds come from the database, not from the environment: only days after the rollup backfill watermark (unless `--include-backfilled`) and after the first day with positions, up to two days ago (UTC), and only days that still have positions. Fine 0.01° rows are rebuilt only where they have not been pruned. Only days that differ are rewritten, so a second run reports nothing.

By default the days up to the backfill watermark are skipped, because the backfill built them from positions. Deleting positions afterwards (`purge_ghosts.py --apply`) leaves those days stale, so add `--include-backfilled` to compare them too. The first day with positions, today, yesterday and days without positions stay excluded either way.

`--apply` first writes the rows it is about to replace to `rollups-backup-<UTC stamp>.csv.gz` next to the database, then rewrites each day in its own transaction. It is safe while the collector runs. As a rough guide, 141 days took about 75 seconds on a Mac; a Raspberry Pi needs longer.

The web server caches heatmap and coverage results for up to 6 hours, so the old results stay visible until the cache expires. Restart `readsbstats-web` to see the repaired data at once.

---

## Ground speed filtering

Three real-time filters applied in the collector before each position is written, plus one post-flight pass:

1. **Hard-limit** — `gs` nulled if it exceeds `RSBS_MAX_GS_CIVIL` (750 kts) for civil aircraft, or `RSBS_MAX_GS_MILITARY` (1800 kts) for military/unknown.
2. **Cross-validation** — `gs` nulled if it deviates from the position-derived implied speed by more than `RSBS_MAX_GS_DEVIATION` (100 kts), when dt ≥ 30 s to the previous accepted position.
3. **MLAT acceleration** — for MLAT positions only, `gs` nulled if the rate of change exceeds `RSBS_MAX_GS_ACCEL` (8.0 kts/s). Catches single-sample multilateration spikes. ADS-B positions are not filtered.

When a flight is closed, a fourth, statistical pass runs over its MLAT readings: if the flight has at least `RSBS_MLAT_OUTLIER_MIN` (default 10) MLAT `gs` values, any value above `RSBS_MLAT_OUTLIER_FACTOR` (default 5.0) × the 75th percentile of the flight's own MLAT `gs` values is nulled and the flight's `max_gs` is recomputed. It catches isolated leading spikes the acceleration filter cannot see (no predecessor, or a large time gap). The pass is skipped when that percentile is 0.

The position itself is always retained — only the `gs` field is set to NULL.

**One-time historical cleanup:**

The scripts are more careful than the live filters. `purge_bad_gs.py` compares only speeds of 300 kts or more, and only between positions at most 120 s apart. `purge_mlat_gs_spikes.py` removes a statistical outlier only above 700 kts; it also corrects a flight's `max_gs` when that is higher than its stored positions. Neither script reads `readsbstats.env`, so if you changed a limit there, pass it as an option.

```bash
# RSBS_DATA_DIR: the value from /etc/readsbstats/readsbstats.env
# Hard-limit and cross-validation (dry run; add --apply to write)
sudo -u readsbstats env RSBS_DATA_DIR=/var/lib/readsbstats \
  /opt/readsbstats/venv/bin/python /opt/readsbstats/scripts/purge_bad_gs.py

# MLAT acceleration spikes + statistical outliers (dry run; add --apply to write)
sudo -u readsbstats env RSBS_DATA_DIR=/var/lib/readsbstats \
  /opt/readsbstats/venv/bin/python /opt/readsbstats/scripts/purge_mlat_gs_spikes.py
```

Options for `purge_bad_gs.py`: `--db PATH`, `--civil-limit` (default `RSBS_MAX_GS_CIVIL`), `--military-limit` (default `RSBS_MAX_GS_MILITARY`), `--deviation` (default `RSBS_MAX_GS_DEVIATION`), `--apply`, `--i-have-a-backup`.

Options for `purge_mlat_gs_spikes.py`: `--db PATH`, `--accel-limit` (default `RSBS_MAX_GS_ACCEL`), `--outlier-factor` (default `RSBS_MLAT_OUTLIER_FACTOR`), `--min-gs-count` (default `RSBS_MLAT_OUTLIER_MIN`, floor 2). `--apply` writes the changes (after an automatic `VACUUM INTO` snapshot; `--i-have-a-backup` skips it).
