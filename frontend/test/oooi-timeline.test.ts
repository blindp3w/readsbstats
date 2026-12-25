import { describe, it, expect } from 'vitest';
import { buildTimeline, formatDuration, hhmmToMinutes } from '@/lib/oooiTimeline';

describe('oooiTimeline', () => {
  it('parses HHMM strictly', () => {
    expect(hhmmToMinutes('0030')).toBe(30);
    expect(hhmmToMinutes('2359')).toBe(1439);
    expect(hhmmToMinutes('2400')).toBeNull();
    expect(hhmmToMinutes('0060')).toBeNull();
    expect(hhmmToMinutes('12:30')).toBeNull();
    expect(hhmmToMinutes(null)).toBeNull();
  });
  it('formats durations', () => {
    expect(formatDuration(0)).toBe('0 min');
    expect(formatDuration(12)).toBe('12 min');
    expect(formatDuration(60)).toBe('1 h');
    expect(formatDuration(85)).toBe('1 h 25 min');
  });
  it('keeps unparseable times as points without durations', () => {
    const items = buildTimeline({ out: 'XXXX', off: '0042', on: null, in: null });
    expect(items).toHaveLength(3);
    expect(items[1]).toMatchObject({ type: 'connector', name: null, duration: null });
  });
  it('rejects absurd taxi legs and negative taxi', () => {
    const items = buildTimeline({ out: '0000', off: '1000', on: '1100', in: '1050' });
    const names = items
      .filter((i) => i.type === 'connector')
      .map((c) => (c as { name: string | null }).name);
    expect(names).toEqual([null, 'Airborne', null]);
  });
  // A2611-34 — taxi legs crossing 00:00 UTC must not be dropped.
  it('wraps midnight on taxi legs too (OUT 2355 -> OFF 0007 = 12 min)', () => {
    const items = buildTimeline({ out: '2355', off: '0007', on: null, in: null });
    expect(items[1]).toMatchObject({ type: 'connector', name: 'Taxi out', duration: 12 });
  });
  it('wraps midnight on taxi-in (ON 2358 -> IN 0006 = 8 min)', () => {
    const items = buildTimeline({ out: null, off: null, on: '2358', in: '0006' });
    expect(items[1]).toMatchObject({ type: 'connector', name: 'Taxi in', duration: 8 });
  });
  it('still rejects a wrapped taxi leg above the taxi cap', () => {
    // 1100 -> 1050 wraps to 1430 min, far above MAX_TAXI_MIN: bad data.
    const items = buildTimeline({ out: null, off: null, on: '1100', in: '1050' });
    expect(items[1]).toMatchObject({ type: 'connector', name: null, duration: null });
  });
});
