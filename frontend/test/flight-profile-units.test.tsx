// A2611-04 — the profile chart must plot values in the user's units.
// /positions/chart returns alt_baro in ft and gs in kts; the axis labels say
// "Alt (m)" / "Speed (km/h)" under metric, so the plotted numbers must match.

import { describe, it, expect, beforeEach, vi } from 'vitest';
import { render, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, Routes, Route } from 'react-router-dom';
import { TooltipProvider } from '@/components/ui/Tooltip';
import { useUnitsStore } from '@/store/units';

let lastOption: any = null;
vi.mock('@/components/charts/EChart', () => ({
  EChart: (props: any) => {
    lastOption = props.option;
    return null;
  },
}));

import FlightPage from '@/pages/Flight';

const DETAIL = {
  flight: {
    id: 7,
    icao_hex: 'aabbcc',
    callsign: 'LO281',
    registration: 'SP-LRF',
    aircraft_type: 'B789',
    type_desc: null,
    flags: 0,
    squawk: null,
    primary_source: 'adsb',
    first_seen: 1_700_000_000,
    last_seen: 1_700_003_600,
    duration_sec: 3600,
    max_alt_baro: 35000,
    max_gs: 400,
    max_distance_nm: null,
    total_positions: 1,
    adsb_positions: 1,
    mlat_positions: 0,
    origin_icao: null,
    dest_icao: null,
    origin_name: null,
    dest_name: null,
    airline_name: null,
  },
  other_flights: [],
  receiver_lat: 52,
  receiver_lon: 21,
};
const POS = [
  {
    ts: 1_700_000_000,
    lat: 52.1,
    lon: 21.0,
    alt_baro: 35000,
    alt_geom: null,
    gs: 400,
    track: 90,
    baro_rate: 0,
    rssi: -10,
    source_type: 'adsb_icao',
  },
];

beforeEach(() => {
  lastOption = null;
  globalThis.localStorage.clear();
  globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
    const path = String(input).split('?')[0];
    let body: unknown = null;
    if (path.endsWith('/flights/7/positions/chart'))
      body = { total: 1, target: 2000, positions: POS };
    else if (path.endsWith('/flights/7/positions'))
      body = { total: 1, limit: 2000, offset: 0, positions: POS };
    else if (path.endsWith('/flights/7')) body = DETAIL;
    return new Response(JSON.stringify(body), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });
  }) as unknown as typeof fetch;
});

async function plotted(units: 'metric' | 'imperial' | 'aeronautical') {
  useUnitsStore.setState({ units });
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  render(
    <QueryClientProvider client={qc}>
      <TooltipProvider>
        <MemoryRouter initialEntries={['/flight/7']}>
          <Routes>
            <Route path="/flight/:id" element={<FlightPage />} />
          </Routes>
        </MemoryRouter>
      </TooltipProvider>
    </QueryClientProvider>,
  );
  await waitFor(() => expect(lastOption?.series?.[0]?.data?.length).toBe(1));
  return {
    alt: lastOption.series[0].data[0][1] as number,
    gs: lastOption.series[1].data[0][1] as number,
    tipAlt: lastOption.series[0].tooltip.valueFormatter as (v: unknown) => string,
    tipGs: lastOption.series[1].tooltip.valueFormatter as (v: unknown) => string,
  };
}

describe('Flight profile chart plots values in the user units', () => {
  it('metric: 35000 ft -> 10668 m and 400 kts -> 741 km/h', async () => {
    const p = await plotted('metric');
    expect(p.alt).toBe(10668);
    expect(p.gs).toBe(741);
  });
  it('imperial: altitude stays in ft, 400 kts -> 460 mph', async () => {
    const p = await plotted('imperial');
    expect(p.alt).toBe(35000);
    expect(p.gs).toBe(460);
  });
  it('aeronautical: unchanged ft / kts', async () => {
    const p = await plotted('aeronautical');
    expect(p.alt).toBe(35000);
    expect(p.gs).toBe(400);
  });
  it('tooltip valueFormatter rounds the value', async () => {
    const p = await plotted('aeronautical');
    expect(p.tipAlt(10668.0000001)).toBe('10668 (Alt (ft))');
  });
  it('a missing value shows as a dash, not as 0', async () => {
    // ECharts calls the formatter for these too.
    const p = await plotted('aeronautical');
    for (const missing of [null, undefined, NaN]) {
      expect(p.tipAlt(missing)).toBe('—');
      expect(p.tipGs(missing)).toBe('—');
    }
    expect(p.tipAlt(0)).toBe('0 (Alt (ft))');
  });
});
