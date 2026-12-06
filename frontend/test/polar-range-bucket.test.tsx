/**
 * A2612-38: PolarRange consumes the real /api/stats/polar bucket shape
 * `{bearing, max_dist_nm}`. The dead `max_distance_nm` fallback (a records /
 * flights field name) is gone.
 */
import { describe, it, expect } from 'vitest';
import { render } from '@testing-library/react';
import { PolarRange, type Bucket } from '@/components/charts/PolarRange';

const SIZE = 200;
const C = SIZE / 2;
const R = SIZE / 2 - 24;

function polygonPoints(buckets: Bucket[]): [number, number][] {
  const { container } = render(<PolarRange buckets={buckets} size={SIZE} />);
  const pts = container.querySelector('polygon')!.getAttribute('points')!;
  return pts.split(' ').map((p) => p.split(',').map(Number) as [number, number]);
}

describe('PolarRange bucket shape (A2612-38)', () => {
  it('plots max_dist_nm: the longest bucket reaches the outer ring, others scale to it', () => {
    const pts = polygonPoints([
      { bearing: 0, max_dist_nm: 50 },
      { bearing: 90, max_dist_nm: 100 },
    ]);
    // bearing 0 (north) at half radius, bearing 90 (east) at full radius
    expect(pts[0][0]).toBeCloseTo(C, 1);
    expect(pts[0][1]).toBeCloseTo(C - R / 2, 1);
    expect(pts[1][0]).toBeCloseTo(C + R, 1);
    expect(pts[1][1]).toBeCloseTo(C, 1);
  });

  it('Bucket is exactly {bearing, max_dist_nm}: the records/flights name is a type error', () => {
    // tsc (tsconfig.app.json includes test/) fails on an unused directive, so
    // re-adding an optional `max_distance_nm` to Bucket breaks `tsc --noEmit`.
    // @ts-expect-error max_distance_nm is not a polar bucket field
    const bad: Bucket = { bearing: 90, max_dist_nm: 1, max_distance_nm: 2 };
    // @ts-expect-error max_dist_nm is required
    const missing: Bucket = { bearing: 90 };
    expect([bad, missing]).toHaveLength(2);
  });
});
