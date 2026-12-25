# SQLite crash-safety hardening: synchronous=FULL + integrity checks

- Status: ACCEPTED (decision 1, `synchronous = FULL`, superseded 2026-06-11 — default is `NORMAL` again; decisions 2–3 stand, amended v2.32.0 and v2.35.29)
- Date: 2026-05-19 (revised 2026-06-11: `synchronous = FULL` superseded by DB performance overhaul Phase 1)

## Context

A power outage hit the Pi. The DB survived intact (WAL mode protected it), but
investigation surfaced three gaps:

1. `synchronous=NORMAL` in WAL mode skips the per-commit WAL fsync — committed
   transactions can be silently lost on power cut. USB HDDs commonly lie about
   `SYNCHRONIZE CACHE` (the SCSI equivalent of fsync), so this matters here.
2. No startup check detects corruption that WAL auto-recovery cannot fix
   (malformed main-DB pages written before the crash).
3. No periodic check catches slow-developing corruption between outages.

The XFS data mount on the reference deployment has write barriers enabled by
default; no mitigation needed at the filesystem layer.

## Decision

**1. `synchronous = FULL`** in both `database.DDL` and `database.connect()`.
This adds one fsync per commit (a few extra ms on USB HDD; negligible for the
5-second poll loop) and guarantees that committed transactions survive power
loss when the underlying disk respects fsync.

**Revision (2026-06-11, DB performance overhaul Phase 1): superseded.** The
default is `synchronous = NORMAL` again, with a new `RSBS_DB_SYNCHRONOUS`
env var (`FULL` | `NORMAL`) to restore the FULL behavior. Two things changed
since this ADR. First, the original cost estimate ("a few extra ms") was
wrong: the production USB HDD was measured at ~67 ms per flush, paid on
every commit. Second, the durability/cost framing was re-examined: WAL +
NORMAL is already corruption-safe — a power cut can lose at most the last
few committed transactions, never the database itself — so FULL only bought
durability for the final few seconds of position data, which for a tracker
re-polling live aircraft every 5 s is not worth a 67 ms fsync per write
(user-approved tradeoff). Operators who prefer per-commit durability set
`RSBS_DB_SYNCHRONOUS=FULL`. Decisions 2 and 3 below (dirty-shutdown
sentinel, integrity-check timers) are unaffected and remain in force.

**2. Dirty-shutdown sentinel** at `<DB_PATH>.parent/.dirty_shutdown`. The
collector writes it on startup and deletes it on graceful shutdown. On the
next startup, if the sentinel is still present, the collector runs
`PRAGMA quick_check(10)` and, on success, `PRAGMA wal_checkpoint(TRUNCATE)`
to clean up. On corruption it logs CRITICAL, sends a Telegram alert and refuses
to start (exit code 2), so it never writes to a damaged database.

**3. Two systemd timers** for proactive checks:

- `readsbstats-dbcheck.timer` — `Sun 03:30` local, runs `PRAGMA quick_check`.
- `readsbstats-dbcheck-full.timer` — `1st Sun 04:00`, runs
  `PRAGMA integrity_check` (catches index/table divergence quick_check misses).

03:00–04:00 local was chosen from 90 days of `receiver_stats`: average 0.3–0.6
aircraft visible (the absolute trough). Blocking the writer briefly during a
check is harmless at that hour.

Both timer services use `OnFailure=notify-telegram@%n.service` so corruption
detected at 03:30 on a Sunday surfaces immediately, not buried in journalctl.

`scripts/check_db.py` is the shared entrypoint: opens read-only via
`?mode=ro` URI (safe against the live writer per WAL semantics), exits 0 on
pass, 1 on corruption, 2 on open/query error.

## Consequences

- One extra fsync per write commit (since the 2026-06-11 revision only with
  `RSBS_DB_SYNCHRONOUS=FULL`). Throughput impact negligible on a 5-second
  poll cadence; measurably worse on a USB HDD only if the disk respects fsync,
  which is the whole point.
- Dirty-shutdown sentinel costs zero on normal restarts. On an unclean restart
  it adds the quick_check time (~6 s on 700 MB DB) plus up to `busy_timeout`
  (30 s) for `wal_checkpoint(TRUNCATE)` to clear active readers.
- Periodic checks scale with DB size. At current growth, quick_check stays
  under 1 min for ~5 GB; integrity_check stays under 5 min for ~5 GB. Beyond
  that, switch the monthly check to `quick_check` only or sample-based.
  (Note 2026-12-25: the times here and in the bullet above were too low. On a cold USB
  HDD, `quick_check` of a 1.8 GB database took over 3 minutes, see the v2.32.0 amendment.
  The weekly check may now run for 30 minutes and the monthly one for 60.)
- Known limitation: if SQLite cannot open the DB at all (rare, header damaged),
  `database.connect()` raises before the integrity check can run. The service exits
  with 1, so systemd retries it up to the start limit, and the Telegram alert is the
  generic "service failed" rather than "DB corruption detected". Acceptable.

## Amendment (v2.32.0)

The fail-closed decision above stands. Its implementation changed in v2.32.0.
On 2026-10-28 a ~1.8 GB database on a USB HDD needed about 3 min 17 s for
`quick_check`, but the unit limits of the time (`CPUQuota=15%`, `MemoryMax=192M`,
which counts page cache) and `TimeoutStartSec=300` killed the check every time.
The sentinel stayed, so the service looped indefinitely, and SIGTERM was ignored
during the check, so a stop ended in SIGKILL after 90 s.

- The check runs in a worker thread. The service sends `EXTEND_TIMEOUT_USEC` and
  a `STATUS=` line every 10 s until `RSBS_STARTUP_CHECK_MAX_SEC` (default 1800) is
  reached, so a hung check is still killed by `TimeoutStartSec`.
- SIGTERM interrupts the check (`sqlite3` `interrupt()`). The service exits 0,
  writes nothing and keeps the sentinel, so the next start checks again.
- The collector runs the check before `init_db()`, so schema migrations never
  write to a database that has not been checked.
- A passing check no longer deletes the collector's sentinel. `main()` had
  already re-created it for the new run, so deleting it meant a second crash
  during that run went undetected. As decided above, only a graceful shutdown
  removes it.
- Unit limits are raised: collector `CPUQuota=50%`, `MemoryMax=1G`; VDL2 ingest
  `CPUQuota=50%`, `MemoryMax=768M`.

## Amendment (v2.35.29): a failed check is not repeated

`Restart=on-failure` started the service again after a failed check. The start
limit (5 starts in 120 s) was meant to end that, but on a large database one
check takes minutes, so the limit was never reached: the full read of a
possibly dying disk and the alert repeated until someone stopped the unit.

- Both units have `RestartPreventExitStatus=2`. The VDL2 ingest has the same startup
  check for `vdl2.db` (its marker is `.vdl2_dirty_shutdown`) and now exits with 2 when
  it fails, like the collector (before: 1, its code for a UDP
  port that cannot be bound, which is worth another try).
- The unit now fails once, so there is one chance to say so. The failure alert
  (`scripts/notify-telegram-failure.sh`) is therefore sent again for about
  20 minutes while Telegram cannot be reached, as after a power cut when the
  router starts more slowly than the Pi.
- The weekly database updater used to skip its run while the collector was
  looping. It now looks at the sentinel itself and writes nothing while it
  exists, and it does not start a collector that exited with 2.
- A check that cannot run at all is treated the same: a person has to look.
