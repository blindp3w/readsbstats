/**
 * Audit-12 #201 — frontend page smoke tests.
 *
 * Renders each top-level page inside the same Provider stack the real app
 * uses (QueryClient + MemoryRouter), with the global `fetch` stubbed to a
 * minimal "no data" shape. The goal is exhaustive coverage of the
 * "doesn't throw on first render" surface — a regression in imports,
 * required props, or initial-state assumptions trips one of these tests
 * before reaching prod.
 *
 * Heavy pages skipped here:
 *   - Map.tsx          — owns LiveMap (MapLibre); LiveMap is globally
 *                        mocked in setup.ts so Map.tsx could now be added
 *                        to the PAGES array if desired. Smoke-tested in
 *                        production via the Playwright suite under
 *                        tests/ui/ in the meantime.
 *   - Hello.tsx        — Phase-0 PoC, not routed (see Audit 12 Phase 6).
 */

import { describe, it, expect, beforeEach, vi } from 'vitest';
import { render, waitFor, type RenderResult } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, Routes, Route } from 'react-router-dom';
import { ErrorBoundary } from '@/components/ErrorBoundary';
import { TooltipProvider } from '@/components/ui/Tooltip';
import { apiUrl } from '@/lib/api';
import type { ReactNode } from 'react';

// ---- shared fetch stub ----
// Every page calls `apiJson` / `apiFetch` which delegate to global `fetch`.
// Return a tiny per-endpoint shape so the page renders its "empty" state.
const FETCH_STUBS: Record<string, unknown> = {
  // /api/stats — field names must match StatsResponse exactly so TopChart normalisation
  // doesn't silently receive undefined for every dataset.
  [apiUrl('stats')]: {
    total_flights: 0,
    total_positions: 0,
    unique_aircraft: 0,
    unique_airlines: 0,
    db_size_bytes: null,
    oldest_flight: null,
    flights_last_24h: 0,
    flights_last_7d: 0,
    source_breakdown: { adsb: 0, mlat: 0, other: 0 },
    top_aircraft_types: [],
    top_airlines: [],
    top_countries: [],
    frequent_aircraft: [],
    top_routes: [],
    top_airports: [],
    hourly_distribution: [],
    daily_unique_aircraft: [],
    altitude_distribution: [],
    military_flights: 0,
    interesting_flights: 0,
    anonymous_flights: 0,
    heatmap: [],
    squawk_counts: {},
    furthest_aircraft: null,
    lifetime: {
      total_flights: 0,
      total_positions: 0,
      unique_aircraft: 0,
      unique_airlines: 0,
      oldest_flight: null,
      db_size_bytes: null,
      source_breakdown: { adsb: 0, mlat: 0, other: 0 },
    },
  },
  [apiUrl('stats/polar')]: { buckets: [] },
  [apiUrl('stats/records')]: { fastest: null, furthest: null, highest: null, longest: null },
  // Shape must match `FlightsResponse` in pages/History.tsx — not just
  // an "empty bag with whatever fields" (audit-12 P8 fix). The old stub
  // returned `{ total, items }` and tests passed only because every page
  // path is null-safe.
  [apiUrl('flights')]: { total: 0, limit: 100, offset: 0, flights: [] },
  [apiUrl('dates')]: { dates: [] },
  [apiUrl('settings')]: {
    lat: 52.0,
    lon: 21.0,
    max_range: 450,
    poll_interval: 5,
    flight_gap: 1800,
    min_positions: 2,
    max_seen_pos: 60,
    max_speed_kts: 2000,
    db_path: 'history.db',
    retention_days: 0,
    purge_interval: 3600,
    photo_cache_days: 30,
    airspace_geojson: '(set)',
    route_cache_days: 30,
    route_interval: 60,
    route_batch: 20,
    route_rate_limit: 1.0,
    adsbx_enabled: 0,
    adsbx_interval: 60,
    adsbx_range: 250,
    adsbx_url: '',
    metrics_enabled: 0,
    metrics_interval: 60,
    stats_json: '(default)',
    health_heartbeat_warn_s: 120,
    health_heartbeat_crit_s: 300,
    health_aircraft_gap_s: 600,
    health_noise_warn_db: -28,
    health_noise_crit_db: -25,
    health_cpu_warn_pct: 80,
    health_cpu_crit_pct: 90,
    health_baseline_weeks: 4,
    health_baseline_min_samples: 3,
    health_msg_drop_pct: 50,
    health_aircraft_drop_pct: 25,
    health_signal_drop_db: 3,
    health_gain_strong_pct: 5,
    health_range_short_days: 7,
    health_range_long_days: 30,
    health_range_ratio: 0.85,
    root_path: '/stats',
    page_size: 100,
    max_page_size: 500,
    telegram_token: 'not set',
    telegram_chat_id: 'not set',
    telegram_summary_time: '21:00',
    telegram_units: 'metric',
    base_url: 'http://homepi.local/stats',
    // Audit-13 A13-101: SettingsPayload includes `time_format`. The
    // missing key meant Settings.tsx rendered `undefined` and App.tsx's
    // clockFormat-seeding effect never ran during smoke tests.
    time_format: '24h',
  },
  [apiUrl('feeders')]: { feeders: [], has_feeders: false },
  [apiUrl('watchlist')]: { entries: [] },
  // Map endpoints — LiveMap itself is globally mocked (see test/setup.ts),
  // but the surrounding page still issues these fetches.
  [apiUrl('map/snapshot')]: {
    at: 0,
    is_live: true,
    receiver_lat: null,
    receiver_lon: null,
    aircraft: [],
  },
  [apiUrl('map/heatmap')]: { points: [], window: '24h', count: 0 },
  [apiUrl('map/coverage')]: { polygon: [], max_range_nm: 0, window: '24h' },
  // Audit-13 A13-100: Gallery.tsx reads `data.aircraft`, not `data.items`.
  // The old `{ total, items }` shape silently fed `undefined.length` into
  // the page, which ErrorBoundary swallowed — masking the page-level break.
  [apiUrl('aircraft/flagged')]: { total: 0, aircraft: [] },
  // MetricsResp shape: { bucket_seconds, metrics: string[], data: number[][] }
  [apiUrl('metrics')]: { bucket_seconds: 60, metrics: [], data: [] },
  // HealthResp shape: { overall, as_of, checks }
  [apiUrl('metrics/health')]: { overall: 'ok', as_of: 0, checks: [] },
  [apiUrl('live')]: { count: 0, aircraft: [] },
  // Gallery uses /api/aircraft/flagged (above); /api/gallery has no
  // consumer in v2 but keep an empty stub in case a legacy path remains.
  [apiUrl('gallery')]: { total: 0, aircraft: [] },
  // Flight page (/flight/1). Shapes match FlightDetail / PositionChartResp /
  // PositionPageResp / PhotoResp (components/flight/types.ts, pages/Flight.tsx).
  // Without these the `/api/flights` prefix fallback served a FlightsResponse
  // to the detail query and the page crashed on `flight.icao_hex`.
  [apiUrl('flights/1')]: {
    flight: {
      id: 1,
      icao_hex: 'aabbcc',
      callsign: 'LO281',
      registration: 'SP-LRF',
      aircraft_type: 'B789',
      type_desc: 'Boeing 787-9',
      flags: 0,
      squawk: null,
      primary_source: 'adsb',
      first_seen: 1_700_000_000,
      last_seen: 1_700_003_600,
      duration_sec: 3600,
      max_alt_baro: null,
      max_gs: null,
      max_distance_nm: null,
      total_positions: 0,
      adsb_positions: 0,
      mlat_positions: 0,
      origin_icao: null,
      dest_icao: null,
      origin_name: null,
      dest_name: null,
      airline_name: null,
    },
    other_flights: [],
    receiver_lat: 52.0,
    receiver_lon: 21.0,
  },
  [apiUrl('flights/1/positions/chart')]: { total: 0, target: 2000, positions: [] },
  [apiUrl('flights/1/positions')]: { total: 0, limit: 2000, offset: 0, positions: [] },
  [apiUrl('flights/1/photo')]: null,
};

function setupFetchStub() {
  const stub = vi.fn(async (input: RequestInfo | URL) => {
    const url = typeof input === 'string' ? input : input.toString();
    // Strip query string for matching
    const path = url.split('?')[0];
    let body = FETCH_STUBS[path];
    if (body === undefined) {
      // Match by suffix to handle photo / aircraft / flight by-id endpoints
      // Longest matching prefix wins (so /api/stats/polar never falls to /api/stats).
      const match = Object.keys(FETCH_STUBS)
        .filter((k) => path.startsWith(k))
        .sort((a, b) => b.length - a.length)[0];
      body = match ? FETCH_STUBS[match] : { ok: true };
    }
    return new Response(JSON.stringify(body), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });
  });
  globalThis.fetch = stub as unknown as typeof fetch;
  return stub;
}

function wrap(ui: ReactNode, route = '/'): ReactNode {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  return (
    <QueryClientProvider client={qc}>
      <ErrorBoundary>
        <TooltipProvider delayDuration={300} skipDelayDuration={500}>
          <MemoryRouter initialEntries={[route]}>{ui}</MemoryRouter>
        </TooltipProvider>
      </ErrorBoundary>
    </QueryClientProvider>
  );
}

beforeEach(() => {
  setupFetchStub();
  // Reset the units store between tests so a previous test can't bleed
  // unit preferences into the next render.
  globalThis.localStorage.clear();
});

// ---------------------------------------------------------------------------
// App-shell + ErrorBoundary
// ---------------------------------------------------------------------------

describe('App shell', () => {
  it('renders without throwing (nav + suspense + outlet wired)', async () => {
    const { default: App } = await import('@/App');
    const { container } = render(
      wrap(
        <Routes>
          <Route element={<App />}>
            <Route index element={<div data-testid="probe-home">home</div>} />
          </Route>
        </Routes>,
      ),
    );
    // <Nav> renders the app shell; the probe inside <Outlet/> shows the
    // route content rendered through suspense.
    await waitFor(() => {
      expect(container.querySelector('main')).toBeTruthy();
    });
  });
});

describe('ErrorBoundary', () => {
  it('passes children through when no error', () => {
    const { getByText } = render(
      <ErrorBoundary>
        <div>healthy</div>
      </ErrorBoundary>,
    );
    expect(getByText('healthy')).toBeTruthy();
  });

  it('renders fallback alert on child render error', () => {
    function Boom(): ReactNode {
      throw new Error('boom');
    }
    // Suppress the noisy console.error from the deliberate throw so test
    // output stays clean.
    const orig = console.error;
    console.error = vi.fn();
    try {
      const { getByRole, getByText } = render(
        <ErrorBoundary>
          <Boom />
        </ErrorBoundary>,
      );
      expect(getByRole('alert')).toBeTruthy();
      expect(getByText('Something went wrong')).toBeTruthy();
      expect(getByText('boom')).toBeTruthy();
    } finally {
      console.error = orig;
    }
  });
});

// ---------------------------------------------------------------------------
// Page smoke tests — render without throwing on minimal/empty data
// ---------------------------------------------------------------------------

interface PageCase {
  name: string;
  route: string;
  importPath: string;
  routeTemplate?: string; // e.g. '/aircraft/:icao' if dynamic
  /** Page-specific element that must be visible once the page has rendered. */
  marker: (r: RenderResult) => HTMLElement[];
}

const byText = (t: string | RegExp) => (r: RenderResult) => r.queryAllByText(t);
const byTestId = (id: string) => (r: RenderResult) => r.queryAllByTestId(id);

const PAGES: PageCase[] = [
  {
    name: 'Settings',
    route: '/settings',
    importPath: '@/pages/Settings',
    marker: byText('history.db'),
  },
  {
    name: 'Feeders',
    route: '/feeders',
    importPath: '@/pages/Feeders',
    marker: byText(/No feeders configured/),
  },
  {
    name: 'Watchlist',
    route: '/watchlist',
    importPath: '@/pages/Watchlist',
    marker: byText(/No entries yet/),
  },
  {
    name: 'History',
    route: '/history',
    importPath: '@/pages/History',
    marker: byText('0 flights match'),
  },
  {
    name: 'Gallery',
    route: '/gallery',
    importPath: '@/pages/Gallery',
    marker: byText('No matching aircraft.'),
  },
  {
    name: 'Stats',
    route: '/',
    importPath: '@/pages/Stats',
    marker: byText('Receiver-wide flight aggregates.'),
  },
  {
    name: 'Metrics',
    route: '/metrics',
    importPath: '@/pages/Metrics',
    marker: byText('Receiver metrics'),
  },
  {
    name: 'Aircraft',
    route: '/aircraft/aabbcc',
    importPath: '@/pages/Aircraft',
    routeTemplate: '/aircraft/:icao',
    marker: byText('back to history'),
  },
  // flight-map-card only renders once the detail query has resolved against the stub.
  {
    name: 'Flight',
    route: '/flight/1',
    importPath: '@/pages/Flight',
    routeTemplate: '/flight/:id',
    marker: byTestId('flight-map-card'),
  },
  // Map: LiveMap is mocked in test/setup.ts so the page is now safe to smoke.
  { name: 'Map', route: '/map', importPath: '@/pages/Map', marker: byTestId('map-mode-live') },
];

// ---------------------------------------------------------------------------
// Map page — milestone-4 redesign assertions
// ---------------------------------------------------------------------------

describe('Map page — command bar', () => {
  // The bar renders desktop + mobile variants in parallel (the unused one is
  // hidden via Tailwind's responsive classes at runtime; in jsdom there is
  // no compiled CSS so both are in the DOM). All assertions therefore use
  // queryAllByTestId and inspect the first match.
  it('renders all three mode toggles', async () => {
    const { default: MapPage } = await import('@/pages/Map');
    const orig = console.error;
    console.error = vi.fn();
    try {
      const result = render(
        wrap(
          <Routes>
            <Route path="/map" element={<MapPage />} />
          </Routes>,
          '/map',
        ),
      );
      // First Map render in the suite cold-loads its lazy chunk; under full-suite
      // load that can exceed waitFor's 1 s default, so allow more headroom here.
      await waitFor(
        () => {
          expect(result.queryAllByTestId('map-mode-live').length).toBeGreaterThan(0);
          expect(result.queryAllByTestId('map-mode-rewind').length).toBeGreaterThan(0);
          expect(result.queryAllByTestId('map-mode-hist').length).toBeGreaterThan(0);
        },
        { timeout: 10000 },
      );
    } finally {
      console.error = orig;
    }
  }, 15000);

  it('reveals scrubber after switching to Rewind', async () => {
    const { default: MapPage } = await import('@/pages/Map');
    const { fireEvent } = await import('@testing-library/react');
    const orig = console.error;
    console.error = vi.fn();
    try {
      const result = render(
        wrap(
          <Routes>
            <Route path="/map" element={<MapPage />} />
          </Routes>,
          '/map',
        ),
      );
      const rewindBtn = await waitFor(() => {
        const els = result.queryAllByTestId('map-mode-rewind');
        if (els.length === 0) throw new Error('mode toggle not ready');
        return els[0];
      });
      // Scrubber is gone in Live mode.
      expect(result.queryAllByTestId('map-rewind-slider').length).toBe(0);
      fireEvent.click(rewindBtn);
      await waitFor(() => {
        expect(result.queryAllByTestId('map-rewind-slider').length).toBeGreaterThan(0);
      });
    } finally {
      console.error = orig;
    }
  });

  it('reveals HIST date picker chip when switching to HIST', async () => {
    const { default: MapPage } = await import('@/pages/Map');
    const { fireEvent } = await import('@testing-library/react');
    const orig = console.error;
    console.error = vi.fn();
    try {
      const result = render(
        wrap(
          <Routes>
            <Route path="/map" element={<MapPage />} />
          </Routes>,
          '/map',
        ),
      );
      const histBtn = await waitFor(() => {
        const els = result.queryAllByTestId('map-mode-hist');
        if (els.length === 0) throw new Error('mode toggle not ready');
        return els[0];
      });
      expect(result.queryAllByTestId('map-hist-date-picker').length).toBe(0);
      fireEvent.click(histBtn);
      await waitFor(() => {
        expect(result.queryAllByTestId('map-hist-date-picker').length).toBe(1);
      });
    } finally {
      console.error = orig;
    }
  });
});

describe('Page smoke — renders without throwing', () => {
  for (const page of PAGES) {
    it(page.name, async () => {
      const mod = await import(/* @vite-ignore */ page.importPath);
      const Page = mod.default;
      const path = page.routeTemplate ?? page.route;
      const orig = console.error;
      // Some pages emit harmless console errors from React Query retry
      // attempts that bubble during the first paint; suppress for the
      // duration so test output stays readable.
      console.error = vi.fn();
      try {
        const result = render(
          wrap(
            <Routes>
              <Route path={path} element={<Page />} />
            </Routes>,
            page.route,
          ),
        );
        // Wait until either the page-specific marker or the ErrorBoundary
        // fallback shows up, then assert the fallback is absent and the
        // marker is visible (a crash can no longer pass as "mounted").
        const crashed = () => result.queryByText('Something went wrong') !== null;
        await waitFor(() => expect(crashed() || page.marker(result).length > 0).toBe(true), {
          timeout: 5000,
        });
        expect(
          crashed(),
          `${page.name} hit the ErrorBoundary: ${result.container.textContent}`,
        ).toBe(false);
        expect(page.marker(result).length).toBeGreaterThan(0);
      } finally {
        console.error = orig;
      }
    });
  }
});
