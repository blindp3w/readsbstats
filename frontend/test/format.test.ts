import { describe, it, expect } from 'vitest';
import {
  fmtAlt,
  fmtSpd,
  fmtDist,
  fmtVertRate,
  fmtDur,
  fmtBytes,
  fmtAgo,
  fmtTs,
  fmtAxisDate,
  convAlt,
  convSpd,
} from '@/lib/format';

describe('convAlt / convSpd (numeric, unrounded-source conversions)', () => {
  it('return null for null/undefined', () => {
    expect(convAlt(null, 'metric')).toBeNull();
    expect(convAlt(undefined, 'aeronautical')).toBeNull();
    expect(convSpd(null, 'imperial')).toBeNull();
    expect(convSpd(undefined, 'metric')).toBeNull();
  });
  it('convAlt: metric converts ft to m, others keep ft', () => {
    expect(convAlt(35000, 'metric')).toBeCloseTo(10668, 6);
    expect(convAlt(35000, 'imperial')).toBe(35000);
    expect(convAlt(35000, 'aeronautical')).toBe(35000);
  });
  it('convSpd: kts to km/h, mph, kts', () => {
    expect(convSpd(100, 'metric')).toBeCloseTo(185.2, 6);
    expect(convSpd(100, 'imperial')).toBeCloseTo(115.078, 6);
    expect(convSpd(100, 'aeronautical')).toBe(100);
  });
  it('convAlt(0) is 0, not null', () => {
    expect(convAlt(0, 'metric')).toBe(0);
    expect(convSpd(0, 'metric')).toBe(0);
  });
});

describe('fmtAlt', () => {
  it('returns — for null/undefined', () => {
    expect(fmtAlt(null, 'metric')).toBe('—');
    expect(fmtAlt(undefined, 'aeronautical')).toBe('—');
  });
  it('metric — ft to m, rounded', () => {
    // 1000 ft = 304.8 m → 305
    expect(fmtAlt(1000, 'metric')).toBe('305 m');
  });
  it('aeronautical — keeps feet', () => {
    expect(fmtAlt(1000, 'aeronautical')).toBe('1,000 ft');
  });
  it('imperial — also feet', () => {
    expect(fmtAlt(1000, 'imperial')).toBe('1,000 ft');
  });
});

describe('fmtSpd', () => {
  it('metric → km/h', () => {
    expect(fmtSpd(100, 'metric')).toBe('185 km/h');
  });
  it('imperial → mph', () => {
    expect(fmtSpd(100, 'imperial')).toBe('115 mph');
  });
  it('aeronautical → kts', () => {
    expect(fmtSpd(100, 'aeronautical')).toBe('100 kts');
  });
});

describe('fmtDist', () => {
  it('metric km', () => {
    expect(fmtDist(100, 'metric')).toBe('185.2 km');
  });
  it('imperial mi', () => {
    expect(fmtDist(100, 'imperial')).toBe('115.1 mi');
  });
  it('aeronautical nm', () => {
    expect(fmtDist(100, 'aeronautical')).toBe('100.0 nm');
  });
});

describe('fmtDur', () => {
  it.each([
    [30, '30s'],
    [60, '1m'],
    [90, '1m 30s'],
    [3600, '1h'],
    [3660, '1h 1m'],
    [7320, '2h 2m'],
  ])('%i sec → %s', (n, expected) => {
    expect(fmtDur(n)).toBe(expected);
  });
  it('returns — for null', () => {
    expect(fmtDur(null)).toBe('—');
  });
});

describe('fmtBytes', () => {
  it('B / KB / MB tiers', () => {
    expect(fmtBytes(512)).toBe('512 B');
    expect(fmtBytes(2048)).toBe('2.0 KB');
    expect(fmtBytes(2 * 1024 * 1024)).toBe('2.0 MB');
  });
});

describe('fmtAgo', () => {
  it('produces relative-time strings', () => {
    const now = 1_700_000_000;
    expect(fmtAgo(now, now)).toBe('0s ago');
    expect(fmtAgo(now - 30, now)).toBe('30s ago');
    expect(fmtAgo(now - 600, now)).toBe('10m ago');
    expect(fmtAgo(now - 7200, now)).toBe('2h ago');
    expect(fmtAgo(now - 86400 * 3, now)).toBe('3d ago');
  });

  it('labels a future timestamp instead of negative "ago" (clock skew)', () => {
    const now = 1_700_000_000;
    expect(fmtAgo(now + 30, now)).toBe('in 30s');
  });
});

describe('fmtTs', () => {
  it('locale string for non-zero', () => {
    expect(fmtTs(1_700_000_000)).not.toBe('—');
  });
  it('— for null/undefined/NaN', () => {
    expect(fmtTs(null)).toBe('—');
    expect(fmtTs(undefined)).toBe('—');
    expect(fmtTs(Number.NaN)).toBe('—');
  });
  // Audit 2026-05-26: epoch 0 (1970-01-01T00:00:00Z) is a valid
  // timestamp and must format to a real string, not the em dash. The
  // earlier `if (!epoch)` shortcut treated 0 as missing.
  it('formats epoch 0 as a real string, not the missing-data dash', () => {
    expect(fmtTs(0)).not.toBe('—');
    expect(fmtTs(0)).toContain('1970');
  });
});

describe('fmtTs clockFormat', () => {
  // 2023-11-14 22:13:20 UTC — an evening hour; test/setup.ts pins TZ=UTC
  // (Vitest itself inherits the machine TZ), so 24h renders 22:13:20.
  const AFTERNOON_EPOCH = 1_700_000_000;

  it('null/undefined return dash regardless of format', () => {
    expect(fmtTs(null, '24h')).toBe('—');
    expect(fmtTs(undefined, '12h')).toBe('—');
  });

  // Audit 2026-05-26: epoch 0 is a valid datetime; the formatter must
  // honour the clock-format selector and emit a real string.
  it('epoch 0 renders with the chosen clock format', () => {
    expect(fmtTs(0, '24h')).not.toBe('—');
    expect(fmtTs(0, '24h')).toContain('1970');
  });

  it('12h and 24h outputs differ for an afternoon/evening epoch', () => {
    expect(fmtTs(AFTERNOON_EPOCH, '12h')).not.toBe(fmtTs(AFTERNOON_EPOCH, '24h'));
  });

  it('24h output contains a two-digit hour 13..23 (locale-robust)', () => {
    expect(fmtTs(AFTERNOON_EPOCH, '24h')).toMatch(/\b(1[3-9]|2[0-3]):/);
  });

  it('24h output does not contain a 1..9-then-colon pattern alone', () => {
    // 12h would emit "10:13:20 PM" or similar; 24h emits "22:13:20".
    // Negative assertion: 24h should NOT have a single-digit hour followed by colon.
    const s = fmtTs(AFTERNOON_EPOCH, '24h');
    expect(s).not.toMatch(/(^|\s)[1-9]:[0-5]\d/);
  });
});

describe('fmtAxisDate', () => {
  it('returns empty string for null/undefined', () => {
    expect(fmtAxisDate(null)).toBe('');
    expect(fmtAxisDate(undefined)).toBe('');
  });

  it('formats a real epoch as a 2-digit day/month pair, no time component', () => {
    // 2023-11-14 12:00:00 UTC — noon keeps the calendar date stable across
    // CI's UTC and local dev timezones. Locale picks the dd/mm vs mm/dd order,
    // so assert the shape + the month rather than a fixed string.
    const s = fmtAxisDate(1_699_963_200);
    expect(s).toMatch(/^\d{2}\D\d{2}$/);
    expect(s).toContain('11');
    expect(s).not.toContain(':');
  });
});

describe('fmtVertRate', () => {
  it('shows m/s for metric and ft/min otherwise, always with a sign', () => {
    expect(fmtVertRate(-2400, 'metric')).toBe('-12.2 m/s');
    expect(fmtVertRate(640, 'metric')).toBe('+3.3 m/s');
    expect(fmtVertRate(-2400, 'aeronautical')).toBe('-2400 ft/min');
    expect(fmtVertRate(640.4, 'imperial')).toBe('+640 ft/min');
  });
  it('gives level flight no sign', () => {
    expect(fmtVertRate(0, 'metric')).toBe('0.0 m/s');
    expect(fmtVertRate(-5, 'metric')).toBe('0.0 m/s');
    expect(fmtVertRate(0, 'aeronautical')).toBe('0 ft/min');
    expect(fmtVertRate(-0.3, 'aeronautical')).toBe('0 ft/min');
  });
  it('shows a dash without a value', () => {
    expect(fmtVertRate(null, 'metric')).toBe('—');
  });
});
