# Open flights survive a clean stop

- Status: ACCEPTED
- Date: 2026-11-29

## Context

On SIGTERM (deploy, `update.sh`, the weekly updater that stops the collector for about 3 minutes, reboot) the collector closed every open flight. Each restart therefore split in-view flights in two and re-sent watchlist and emergency-squawk Telegram alerts. The docs already said that `active_flights` persists open flights across restarts, so the code contradicted the docs (audit A2611-11).

## Decision

- On a clean stop the collector keeps open flights in `active_flights`. The next start continues each one under the same flight id.
- The restored flight takes `last_seen` from its flight row. A flight restored after a crash that had been open longer than the gap was previously split on its next position, because the restore used the open time.
- Emergency-squawk dedupe is rebuilt at startup from the flight's last squawk, so an alert already sent is not sent again.
- A flight whose aircraft was last seen more than `RSBS_FLIGHT_GAP` ago is closed by the first poll after the start, as after a crash.
- `/api/live` and the watchlist `airborne` state use the same freshness rule, so rows frozen while the collector is stopped are not shown as live.

## Alternatives considered

- **Keep closing flights on shutdown and fix the docs.** Rejected. Every restart would keep splitting flights, inflating flight counts and re-sending alerts.

## Consequences

- A clean restart no longer splits flights or repeats alerts.
- Stale rows left by a stopped collector are hidden by the gap rule.
- The deploy that upgrades to v2.35.0 still splits flights once, because the older version closes them on shutdown.
- A stop longer than `RSBS_FLIGHT_GAP` behaves like a crash: flights opened before the stop are closed by the first poll after the start.
