// A2611-45: KPI sparklines must plot the right data.
//  - Position fixes used hourly_distribution (flights per hour-of-day) — wrong
//    metric; it now uses the daily `positions` series.
//  - 24h range has no chronological per-hour series for Flights/Positions, so
//    those sparklines are hidden (same as Unique aircraft).
import { describe, it, expect, beforeEach, vi } from 'vitest';
import { render, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, Routes, Route } from 'react-router-dom';
import { TooltipProvider } from '@/components/ui/Tooltip';
import StatsPage from '@/pages/Stats';

const POSITIONS = [100, 400, 250, 900, 50, 700, 300];
const DAILY = POSITIONS.map((p, i) => ({
  day: `2026-11-${String(20 + i).padStart(2, '0')}`,
  unique_aircraft: 10 + i,
  flights: 20 + i * 3,
  positions: p,
}));
const HOURLY = Array.from({ length: 24 }, (_, h) => ({ hour: h, count: (h * 7) % 13 }));

const STATS_PAYLOAD = {
  total_flights: 42,
  total_positions: 2700,
  unique_aircraft: 30,
  unique_airlines: 5,
  db_size_bytes: 1234,
  oldest_flight: 1_700_000_000,
  flights_last_24h: 12,
  flights_last_7d: 80,
  source_breakdown: { adsb: 80, mlat: 18, other: 2 },
  top_aircraft_types: [],
  top_airlines: [],
  top_countries: [],
  frequent_aircraft: [],
  top_routes: [],
  top_airports: [],
  hourly_distribution: HOURLY,
  daily_unique_aircraft: DAILY,
  altitude_distribution: [],
  military_flights: 0,
  interesting_flights: 0,
  anonymous_flights: 0,
  heatmap: [],
  squawk_counts: {},
  furthest_aircraft: null,
};

beforeEach(() => {
  globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
    const url = typeof input === 'string' ? input : input.toString();
    const path = url.split('?')[0];
    let body: unknown = { ok: true };
    if (path.endsWith('/api/stats')) body = STATS_PAYLOAD;
    else if (path.endsWith('/api/stats/polar')) body = { buckets: [] };
    else if (path.endsWith('/api/stats/records'))
      body = { fastest: null, furthest: null, highest: null, longest: null };
    return new Response(JSON.stringify(body), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });
  }) as unknown as typeof fetch;
  globalThis.localStorage.clear();
});

function renderPage(route: string) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  return render(
    <QueryClientProvider client={qc}>
      <TooltipProvider delayDuration={0}>
        <MemoryRouter initialEntries={[route]}>
          <Routes>
            <Route path="/" element={<StatsPage />} />
          </Routes>
        </MemoryRouter>
      </TooltipProvider>
    </QueryClientProvider>,
  );
}

// Reproduce KpiSparkline's y mapping so we can assert the plotted series.
function ys(points: string): number[] {
  return points.split(' ').map((p) => Number(p.split(',')[1]));
}
function expectedYs(data: number[]): number[] {
  const min = Math.min(...data);
  const max = Math.max(...data);
  const range = max - min || 1;
  return data.map((v) => Number((1 + 22 - ((v - min) / range) * 22).toFixed(2)));
}

describe('Stats KPI sparklines (A2611-45)', () => {
  it('24h: no Flights and no Positions sparkline', async () => {
    const { getByTestId } = renderPage('/?range=24h');
    await waitFor(() => expect(getByTestId('kpi-flights').textContent).toContain('42'));
    expect(within(getByTestId('kpi-flights')).queryByTestId('kpi-sparkline')).toBeNull();
    expect(within(getByTestId('kpi-positions')).queryByTestId('kpi-sparkline')).toBeNull();
    expect(within(getByTestId('kpi-unique-aircraft')).queryByTestId('kpi-sparkline')).toBeNull();
  });

  it('7d: Positions sparkline is built from daily positions in day order', async () => {
    const { getByTestId } = renderPage('/?range=7d');
    await waitFor(() =>
      expect(within(getByTestId('kpi-positions')).queryByTestId('kpi-sparkline')).not.toBeNull(),
    );
    const poly = within(getByTestId('kpi-positions'))
      .getByTestId('kpi-sparkline')
      .querySelector('polyline')!;
    expect(ys(poly.getAttribute('points')!)).toEqual(expectedYs(POSITIONS));
  });

  it('7d: Flights sparkline is built from daily flights', async () => {
    const { getByTestId } = renderPage('/?range=7d');
    await waitFor(() =>
      expect(within(getByTestId('kpi-flights')).queryByTestId('kpi-sparkline')).not.toBeNull(),
    );
    const poly = within(getByTestId('kpi-flights'))
      .getByTestId('kpi-sparkline')
      .querySelector('polyline')!;
    expect(ys(poly.getAttribute('points')!)).toEqual(expectedYs(DAILY.map((d) => d.flights)));
  });
});

describe('Stats flag pills window (A2611-47)', () => {
  function statsFetchParams(): URLSearchParams {
    const calls = (globalThis.fetch as unknown as { mock: { calls: unknown[][] } }).mock.calls;
    const url = calls.map((c) => String(c[0])).find((u) => u.includes('/api/stats?'))!;
    return new URLSearchParams(url.split('?')[1]);
  }

  it('pills carry the exact from/to the page sent to /api/stats', async () => {
    const { getByTestId } = renderPage('/?range=7d');
    await waitFor(() => expect(getByTestId('flag-pill-military')).toBeTruthy());
    const q = statsFetchParams();
    expect(q.get('from')).toBeTruthy();
    expect(getByTestId('flag-pill-military').getAttribute('href')).toBe(
      `/history?flags=military&from=${q.get('from')}&to=${q.get('to')}`,
    );
  });

  it('custom window is passed through verbatim', async () => {
    const { getByTestId } = renderPage('/?from=1700000000&to=1700604800');
    await waitFor(() => expect(getByTestId('flag-pill-anonymous')).toBeTruthy());
    expect(getByTestId('flag-pill-anonymous').getAttribute('href')).toBe(
      '/history?flags=anonymous&from=1700000000&to=1700604800',
    );
  });

  it('all-time: no window on the links', async () => {
    const { getByTestId } = renderPage('/?range=all');
    await waitFor(() => expect(getByTestId('flag-pill-military')).toBeTruthy());
    expect(getByTestId('flag-pill-military').getAttribute('href')).toBe('/history?flags=military');
  });
});
