// Audit-13 Phase 6: `store/clockFormat.ts` direct unit tests.
// Mirrors `units.test.ts` shape. The store backs the user's 24h/12h
// preference. Audit 2026-12 A2612-08: an explicit override
// (rsbs_clock_format_override) always wins; the server default
// (/api/settings.time_format) is applied on every boot via seedClockFormat()
// and cached under rsbs_clock_format_seed for the first paint only.

import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import {
  useClockStore,
  getClockFormat,
  hasStoredClockFormat,
  seedClockFormat,
  CLOCK_FORMAT_OVERRIDE_KEY,
  CLOCK_FORMAT_SEED_KEY,
  CLOCK_FORMAT_LEGACY_KEY,
} from '@/store/clockFormat';

beforeEach(() => {
  localStorage.clear();
  // Reset the in-memory store so a previous test's mutation doesn't leak
  // into the "no localStorage value" test below (the store's initial
  // value is captured at module-import time, not per-test).
  useClockStore.setState({ clockFormat: '24h' });
});

afterEach(() => {
  vi.restoreAllMocks();
});

// The store captures its initial value at module-import time, so each
// initial-state case re-imports a fresh module against seeded localStorage.
async function freshClock() {
  vi.resetModules();
  return import('@/store/clockFormat');
}

describe('clockFormat store — initial value from localStorage', () => {
  it('defaults to 24h when nothing is stored', async () => {
    const m = await freshClock();
    expect(m.getClockFormat()).toBe('24h');
  });

  it('restores a stored 12h override', async () => {
    localStorage.setItem(CLOCK_FORMAT_OVERRIDE_KEY, '12h');
    const m = await freshClock();
    expect(m.getClockFormat()).toBe('12h');
  });

  it('restores a cached 12h seed for the first paint', async () => {
    localStorage.setItem(CLOCK_FORMAT_SEED_KEY, '12h');
    const m = await freshClock();
    expect(m.getClockFormat()).toBe('12h');
  });

  it('override beats the cached seed at load', async () => {
    localStorage.setItem(CLOCK_FORMAT_OVERRIDE_KEY, '24h');
    localStorage.setItem(CLOCK_FORMAT_SEED_KEY, '12h');
    const m = await freshClock();
    expect(m.getClockFormat()).toBe('24h');
  });

  it('falls back to the seed when the override is garbage', async () => {
    localStorage.setItem(CLOCK_FORMAT_OVERRIDE_KEY, '25h');
    localStorage.setItem(CLOCK_FORMAT_SEED_KEY, '12h');
    const m = await freshClock();
    expect(m.getClockFormat()).toBe('12h');
  });

  it('falls back to 24h on a garbage stored value', async () => {
    localStorage.setItem(CLOCK_FORMAT_OVERRIDE_KEY, '25h');
    const m = await freshClock();
    expect(m.getClockFormat()).toBe('24h');
  });

  it('falls back to 24h when localStorage.getItem throws', async () => {
    vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => {
      throw new Error('SecurityError');
    });
    const m = await freshClock();
    expect(m.getClockFormat()).toBe('24h');
  });
});

describe('clockFormat store — legacy key (A2612-08)', () => {
  it('deletes the legacy key at module load and never reads it', async () => {
    localStorage.setItem(CLOCK_FORMAT_LEGACY_KEY, '12h');
    const m = await freshClock();
    expect(localStorage.getItem(CLOCK_FORMAT_LEGACY_KEY)).toBeNull();
    expect(m.getClockFormat()).toBe('24h');
    expect(m.hasStoredClockFormat()).toBe(false);
  });

  it('a legacy 12h value does not block a later server seed', async () => {
    localStorage.setItem(CLOCK_FORMAT_LEGACY_KEY, '24h');
    const m = await freshClock();
    m.seedClockFormat('12h');
    expect(m.getClockFormat()).toBe('12h');
  });

  it('survives localStorage.removeItem throwing at load', async () => {
    vi.spyOn(Storage.prototype, 'removeItem').mockImplementation(() => {
      throw new Error('SecurityError');
    });
    const m = await freshClock();
    expect(m.getClockFormat()).toBe('24h');
  });
});

describe('clockFormat store — seed vs override (A2612-08)', () => {
  it('seed changes the state and writes only the seed key', () => {
    seedClockFormat('12h');
    expect(getClockFormat()).toBe('12h');
    expect(localStorage.getItem(CLOCK_FORMAT_SEED_KEY)).toBe('12h');
    expect(localStorage.getItem(CLOCK_FORMAT_OVERRIDE_KEY)).toBeNull();
    expect(hasStoredClockFormat()).toBe(false);
  });

  it('a later seed with a different value takes effect even when a seed is cached', () => {
    seedClockFormat('12h');
    seedClockFormat('24h');
    expect(getClockFormat()).toBe('24h');
    expect(localStorage.getItem(CLOCK_FORMAT_SEED_KEY)).toBe('24h');
  });

  it('an override wins over a seed and over the cached seed; the override is never rewritten', () => {
    useClockStore.getState().setClockFormat('24h');
    seedClockFormat('12h');
    expect(getClockFormat()).toBe('24h');
    expect(localStorage.getItem(CLOCK_FORMAT_OVERRIDE_KEY)).toBe('24h');
  });

  it('an override present in storage (not set this session) also blocks the seed', () => {
    localStorage.setItem(CLOCK_FORMAT_OVERRIDE_KEY, '24h');
    seedClockFormat('12h');
    expect(getClockFormat()).toBe('24h');
  });

  it('seed does not blow up when localStorage.setItem throws; state still flips', () => {
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new Error('QuotaExceeded');
    });
    expect(() => seedClockFormat('12h')).not.toThrow();
    expect(getClockFormat()).toBe('12h');
  });
});

describe('clockFormat store', () => {

  it('persists changes to localStorage under the override key', () => {
    useClockStore.getState().setClockFormat('12h');
    expect(localStorage.getItem(CLOCK_FORMAT_OVERRIDE_KEY)).toBe('12h');
    expect(localStorage.getItem(CLOCK_FORMAT_SEED_KEY)).toBeNull();
    expect(getClockFormat()).toBe('12h');
  });

  it('hasStoredClockFormat returns false on empty storage', () => {
    expect(hasStoredClockFormat()).toBe(false);
  });

  it('hasStoredClockFormat returns true after setClockFormat', () => {
    useClockStore.getState().setClockFormat('24h');
    expect(hasStoredClockFormat()).toBe(true);
  });

  it('does not blow up when localStorage throws (Safari private mode etc.)', () => {
    // jsdom's Storage ignores own-property assignment, so spy on the prototype.
    const spy = vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new Error('QuotaExceeded');
    });
    expect(() => useClockStore.getState().setClockFormat('12h')).not.toThrow();
    expect(spy).toHaveBeenCalled(); // the throwing path was really exercised
    // In-memory state still flips even if persistence failed.
    expect(getClockFormat()).toBe('12h');
  });

  it('hasStoredClockFormat returns false when localStorage.getItem throws', () => {
    const spy = vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => {
      throw new Error('SecurityError');
    });
    expect(hasStoredClockFormat()).toBe(false);
    expect(spy).toHaveBeenCalled();
  });
});
