/**
 * A2612-07: the Aircraft page's sort set must match what it renders. Source
 * (primary_source) is sortable there; ICAO and Reg are constant for one
 * airframe, so they render as plain headers (no button, no aria-sort).
 */
import { describe, it, expect, beforeEach, vi } from 'vitest';
import { render, screen, waitFor, fireEvent } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, Routes, Route } from 'react-router-dom';
import { TooltipProvider } from '@/components/ui/Tooltip';
import AircraftPage from '@/pages/Aircraft';

const FLIGHT = {
  id: 1,
  icao_hex: '48e95d',
  callsign: 'LOT1',
  registration: 'SP-LYF',
  aircraft_type: 'B38M',
  flags: 0,
  primary_source: 'adsb',
  first_seen: 1_749_000_000,
  last_seen: 1_749_000_600,
  duration_sec: 600,
  max_alt_baro: 30000,
  max_gs: 400,
  max_distance_nm: 80,
  total_positions: 120,
};

let flightUrls: string[] = [];

function stubFetch() {
  flightUrls = [];
  globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
    const url = typeof input === 'string' ? input : input.toString();
    let body: unknown = {};
    if (url.includes('/flights')) {
      flightUrls.push(url);
      body = {
        total: 1,
        icao_hex: '48e95d',
        aircraft_info: { registration: 'SP-LYF', first_seen: 1, last_seen: 2 },
        flights: [FLIGHT],
      };
    } else if (url.includes('/photo')) body = null;
    else if (url.includes('/api/watchlist')) body = { entries: [] };
    else if (url.includes('/api/health')) body = { vdl2: { enabled: false, available: false } };
    return new Response(JSON.stringify(body), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });
  }) as unknown as typeof fetch;
}

function renderAircraft(search = '') {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  return render(
    <QueryClientProvider client={qc}>
      <TooltipProvider delayDuration={0}>
        <MemoryRouter initialEntries={[`/aircraft/48e95d${search}`]}>
          <Routes>
            <Route path="/aircraft/:icao" element={<AircraftPage />} />
          </Routes>
        </MemoryRouter>
      </TooltipProvider>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  globalThis.localStorage.clear();
  stubFetch();
});

describe('Aircraft page sort keys (A2612-07)', () => {
  it('clicking Source sorts by primary_source and marks the header', async () => {
    renderAircraft();
    const btn = await screen.findByTestId('flights-sort-primary_source');
    fireEvent.click(btn);
    await waitFor(() =>
      expect(flightUrls.some((u) => u.includes('sort_by=primary_source'))).toBe(true),
    );
    await waitFor(() =>
      expect(
        screen.getByTestId('flights-sort-primary_source').closest('th')!.getAttribute('aria-sort'),
      ).toBe('ascending'),
    );
  });

  it('a sort_by=primary_source URL is honoured on load', async () => {
    renderAircraft('?sort_by=primary_source&sort_dir=asc');
    await screen.findByTestId('flights-sort-primary_source');
    await waitFor(() => expect(flightUrls.length).toBeGreaterThan(0));
    expect(flightUrls[0]).toContain('sort_by=primary_source');
  });

  it('ICAO and Reg are not sortable on the per-aircraft page', async () => {
    renderAircraft();
    await screen.findByTestId('flights-sort-primary_source');
    expect(screen.queryByTestId('flights-sort-icao_hex')).toBeNull();
    expect(screen.queryByTestId('flights-sort-registration')).toBeNull();
    // the headers are still there as plain text
    expect(screen.getByText('ICAO')).toBeTruthy();
    expect(screen.getByText('Reg')).toBeTruthy();
  });

  it('icao_hex / registration in the URL fall back to first_seen', async () => {
    renderAircraft('?sort_by=registration');
    await waitFor(() => expect(flightUrls.length).toBeGreaterThan(0));
    expect(flightUrls[0]).toContain('sort_by=first_seen');
  });
});

// A2612-45: the exact query the page builds.
describe('Aircraft page flights query (A2612-45)', () => {
  const params = (url: string) => new URLSearchParams(url.split('?')[1]);

  it('default request: sort_by=first_seen, sort_dir=desc, limit=100, offset=0', async () => {
    renderAircraft();
    await waitFor(() => expect(flightUrls.length).toBeGreaterThan(0));
    expect(flightUrls[0]).toContain('/aircraft/48e95d/flights?');
    const p = params(flightUrls[0]);
    expect(p.get('sort_by')).toBe('first_seen');
    expect(p.get('sort_dir')).toBe('desc');
    expect(p.get('limit')).toBe('100');
    expect(p.get('offset')).toBe('0');
  });

  it('forwards ?sort_dir=asc and ?offset=100', async () => {
    renderAircraft('?sort_dir=asc&offset=100');
    await waitFor(() => expect(flightUrls.length).toBeGreaterThan(0));
    const p = params(flightUrls[0]);
    expect(p.get('sort_dir')).toBe('asc');
    expect(p.get('offset')).toBe('100');
  });

  it('changing the sort from page 2 resets offset to 0', async () => {
    renderAircraft('?offset=100');
    await waitFor(() => expect(params(flightUrls.at(-1)!).get('offset')).toBe('100'));
    fireEvent.click(await screen.findByTestId('flights-sort-primary_source'));
    await waitFor(() => {
      const p = params(flightUrls.at(-1)!);
      expect(p.get('sort_by')).toBe('primary_source');
      expect(p.get('sort_dir')).toBe('asc');
      expect(p.get('offset')).toBe('0');
    });
  });
});
