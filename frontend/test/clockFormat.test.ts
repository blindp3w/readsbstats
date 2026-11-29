// Audit-13 Phase 6: `store/clockFormat.ts` direct unit tests.
// Mirrors `units.test.ts` shape. The store backs the user's 24h/12h
// preference, persisted to localStorage; App.tsx seeds it from
// /api/settings.time_format on first boot ONLY when storage is empty.

import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import {
  useClockStore,
  getClockFormat,
  hasStoredClockFormat,
  CLOCK_FORMAT_KEY,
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

  it('restores a stored 12h value', async () => {
    localStorage.setItem(CLOCK_FORMAT_KEY, '12h');
    const m = await freshClock();
    expect(m.getClockFormat()).toBe('12h');
  });

  it('falls back to 24h on a garbage stored value', async () => {
    localStorage.setItem(CLOCK_FORMAT_KEY, '25h');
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

describe('clockFormat store', () => {

  it('persists changes to localStorage under the canonical key', () => {
    useClockStore.getState().setClockFormat('12h');
    expect(localStorage.getItem(CLOCK_FORMAT_KEY)).toBe('12h');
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
