import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { useUnitsStore } from '@/store/units';

beforeEach(() => {
  localStorage.clear();
});

afterEach(() => {
  vi.restoreAllMocks();
});

// The store captures its initial value at module-import time, so each
// initial-state case re-imports a fresh module against seeded localStorage.
async function freshUnits() {
  vi.resetModules();
  return import('@/store/units');
}

describe('units store — initial value from localStorage', () => {
  it('defaults to metric when nothing is stored', async () => {
    const m = await freshUnits();
    expect(m.useUnitsStore.getState().units).toBe('metric');
    expect(localStorage.getItem('rsbs_units')).toBeNull();
  });

  it('restores a stored valid value', async () => {
    localStorage.setItem('rsbs_units', 'imperial');
    const m = await freshUnits();
    expect(m.useUnitsStore.getState().units).toBe('imperial');
  });

  it('migrates the legacy "aero" value to "aeronautical" and rewrites the key', async () => {
    localStorage.setItem('rsbs_units', 'aero');
    const m = await freshUnits();
    expect(m.useUnitsStore.getState().units).toBe('aeronautical');
    expect(localStorage.getItem('rsbs_units')).toBe('aeronautical');
  });

  it('falls back to metric on a garbage stored value', async () => {
    localStorage.setItem('rsbs_units', 'furlongs');
    const m = await freshUnits();
    expect(m.useUnitsStore.getState().units).toBe('metric');
  });

  it('falls back to metric when localStorage.getItem throws', async () => {
    vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => {
      throw new Error('SecurityError');
    });
    const m = await freshUnits();
    expect(m.useUnitsStore.getState().units).toBe('metric');
  });
});

describe('units store', () => {
  it('persists changes', () => {
    useUnitsStore.getState().setUnits('imperial');
    expect(localStorage.getItem('rsbs_units')).toBe('imperial');
    expect(useUnitsStore.getState().units).toBe('imperial');
  });

  it('does not blow up when localStorage throws (Safari private mode etc.)', () => {
    // jsdom's Storage ignores own-property assignment, so spy on the prototype.
    const spy = vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new Error('QuotaExceeded');
    });
    expect(() => useUnitsStore.getState().setUnits('aeronautical')).not.toThrow();
    expect(spy).toHaveBeenCalled(); // the throwing path was really exercised
    // In-memory state still flips even if persistence failed.
    expect(useUnitsStore.getState().units).toBe('aeronautical');
  });
});
