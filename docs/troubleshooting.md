# Troubleshooting

Start here when readsbstats shows nothing, stops recording or shows an empty map. The commands run on the Pi. MCP server problems have [their own table](mcp.md#troubleshooting).

## First look

```bash
systemctl status readsbstats-collector readsbstats-web --no-pager
curl -s http://127.0.0.1:8080/api/health          # expect "status":"ok"
journalctl -u readsbstats-collector -n 50 --no-pager
```

`/api/health` only says that the web server can read the database. It does not say that new flights arrive.

## No aircraft and no new flights

1. **Does readsb write its file?** Run this twice, a few seconds apart. The time must change:

   ```bash
   ls -l --time-style=full-iso /run/readsb/aircraft.json
   ```

   - The file is missing or its time stands still: the problem is in readsb or the receiver, not in readsbstats. Check `systemctl status readsb`, `journalctl -u readsb -n 50` and the SDR's USB connection (`lsusb`). readsbstats goes on by itself once the file is updated again.
   - The file is fine, but the collector may not read it: run `sudo usermod -aG readsb readsbstats`, then `sudo systemctl restart readsbstats-collector`.
   - Your readsb writes somewhere else: set `RSBS_AIRCRAFT_JSON`, see [Configuration](configuration.md).

2. **What does the collector say?**

   | Journal of `readsbstats-collector` | Meaning |
   |---|---|
   | `aircraft.json cannot be read` | The file is missing, unreadable or not valid JSON, see step 1 |
   | `aircraft.json is not being updated` | readsb has not written for a minute, see step 1 |
   | `Poll error (N in a row)` | The update failed, usually because of the database. The error follows in the log. Check free space with `df -h` |
   | `aircraft.json 'now' is …` | The time in the file does not fit the Pi's clock. Check `timedatectl` |
   | `DB CORRUPTION DETECTED` | See [Database integrity & startup recovery](operations.md#database-integrity--startup-recovery) |

3. **Is the receiver location right?** Positions more than `RSBS_MAX_RANGE` (450 nautical miles) from it are dropped, and the default location is only an example near Warsaw. Set `RSBS_LAT` and `RSBS_LON` to your receiver and restart both services.

## The collector does not start, or hangs

- **`activating` for minutes after a crash or power cut** is normal. The collector checks the database first, and the web page stays down until it is done. `systemctl status readsbstats-collector` shows the progress, for example `quick_check running, 95 s`. See [Database integrity & startup recovery](operations.md#database-integrity--startup-recovery).
- **`failed`**: read the reason with `journalctl -u readsbstats-collector -n 100`. Exit code 2 (`status=2/INVALIDARGUMENT`) means that the database check failed, and the collector stays stopped: follow the recovery steps in the same section. Do not delete the sentinel file (`.dirty_shutdown`) to get past it. Stop `readsbstats-web` as well: it still runs and may write to the damaged database.
- **`active`, but nothing is recorded and the journal is silent**: check the disk (`df -h`, `sudo dmesg | tail`), then `sudo systemctl restart readsbstats-collector`. Flights in view continue after the restart.

## Blank page or empty map

| What you see | Cause | Fix |
|---|---|---|
| Map tiles say "API KEY REQUIRED" | No CARTO key | Set `RSBS_CARTO_API_KEY` ([README](../README.md#installation)), restart `readsbstats-web` |
| The map background is empty, aircraft are visible | The browser cannot load tiles from CARTO | Check the browser's internet access and content blockers |
| The map works, but there are no aircraft | No data arrives | See [No aircraft and no new flights](#no-aircraft-and-no-new-flights) |
| The Metrics page says "No metrics recorded" | Receiver metrics are off by default | Set `RSBS_METRICS_ENABLED=1`, restart `readsbstats-collector` |
| The whole page is blank | The page's scripts do not load | Reload without the cache. If that does not help, look for 404s in the browser's network tab. `RSBS_ROOT_PATH` must be `/stats`, and nginx must include the current `nginx-readsbstats.conf` |
| `{"detail":"Not Found"}` on every page | The web server started without a built frontend; it looks for it only at the start | Build it and deploy again with `update.sh`, see [Updating code](operations.md#updating-code) |
| HTTP 400 `Unknown host name. Add it to RSBS_ALLOWED_HOSTS.` | The address you typed is not on your list of allowed names | Add the name to `RSBS_ALLOWED_HOSTS`, restart `readsbstats-web` |
| HTTP 502 | The web server is down or still waiting for the database check | `systemctl status readsbstats-web` |
| "Still computing" on Stats or Gallery, or HTTP 503 with `Retry-After` | A large query is running, often right after a restart | Wait, the page updates by itself |

## Reporting a problem

Open an [issue](https://github.com/blindp3w/readsbstats/issues) with the version (`sudo grep ^version /opt/readsbstats/pyproject.toml`), what you see and the journal lines around it. Remove your coordinates, tokens and chat IDs first. Report security problems as described in the [security policy](../SECURITY.md).
