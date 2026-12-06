import { create } from 'zustand';

// Clock-format store mirrors store/units.ts. The backend exposes its default
// via RSBS_TIME_FORMAT → /api/settings.time_format.
//
// Two localStorage keys (Audit 2026-12 A2612-08):
//   - rsbs_clock_format_override — an EXPLICIT user choice (future toggle or
//     devtools), written only by setClockFormat(). It always wins.
//   - rsbs_clock_format_seed — a cache of the last server value, written by
//     seedClockFormat() on every boot and read only for the first paint, so a
//     12h server doesn't flash 24h. A changed RSBS_TIME_FORMAT therefore shows
//     up on the next /api/settings response.
// The legacy single key rsbs_clock_format conflated the two (a saved seed was
// indistinguishable from an override, so the server value was never read
// again); it is deleted once at module load and never read.

export type ClockFormat = '24h' | '12h';

export const CLOCK_FORMAT_OVERRIDE_KEY = 'rsbs_clock_format_override';
export const CLOCK_FORMAT_SEED_KEY = 'rsbs_clock_format_seed';
export const CLOCK_FORMAT_LEGACY_KEY = 'rsbs_clock_format';

function readKey(key: string): ClockFormat | null {
  try {
    const v = localStorage.getItem(key);
    if (v === '24h' || v === '12h') return v;
  } catch {
    /* localStorage unavailable (private mode) — fall through */
  }
  return null;
}

function writeKey(key: string, f: ClockFormat): void {
  try {
    localStorage.setItem(key, f);
  } catch {
    /* ignore */
  }
}

// One-time cleanup of the pre-A2612-08 key.
try {
  localStorage.removeItem(CLOCK_FORMAT_LEGACY_KEY);
} catch {
  /* ignore */
}

export function hasStoredClockFormat(): boolean {
  try {
    return localStorage.getItem(CLOCK_FORMAT_OVERRIDE_KEY) !== null;
  } catch {
    return false;
  }
}

function readStored(): ClockFormat {
  return readKey(CLOCK_FORMAT_OVERRIDE_KEY) ?? readKey(CLOCK_FORMAT_SEED_KEY) ?? '24h';
}

interface ClockStore {
  clockFormat: ClockFormat;
  /** Explicit user choice: persisted as the override, always wins. */
  setClockFormat: (f: ClockFormat) => void;
}

export const useClockStore = create<ClockStore>((set) => ({
  clockFormat: readStored(),
  setClockFormat: (f) => {
    writeKey(CLOCK_FORMAT_OVERRIDE_KEY, f);
    set({ clockFormat: f });
  },
}));

// Apply the server default (/api/settings.time_format). Unless an explicit
// override exists it becomes the state; it is always cached for the next
// first paint.
export function seedClockFormat(f: ClockFormat): void {
  writeKey(CLOCK_FORMAT_SEED_KEY, f);
  if (hasStoredClockFormat()) return;
  useClockStore.setState({ clockFormat: f });
}

// Snapshot accessor for non-render contexts (CSV export, fmtTs default, etc).
export function getClockFormat(): ClockFormat {
  return useClockStore.getState().clockFormat;
}
