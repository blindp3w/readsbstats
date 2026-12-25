/**
 * Map page: failed overlays are visible (A2612-64), aircraft can be opened from
 * the keyboard (A2612-67), and the height follows the measured nav (A2612-69).
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';
import { TooltipProvider } from '@/components/ui/Tooltip';
import MapPage from '@/pages/Map';

const AC = {
  flight_id: 7,
  icao_hex: 'abc123',
  callsign: 'TST1',
  registration: 'X-TEST',
  aircraft_type: 'A320',
  category: null,
  primary_source: 'adsb',
  flags: 0,
  origin_icao: null,
  dest_icao: null,
  lat: 52,
  lon: 21,
  ts: 1,
  alt_baro: 1000,
  gs: 100,
  track: 0,
  source_type: 'adsb_icao',
  seconds_ago: 1,
  trail: [],
};
const failing = new Set<string>();

beforeEach(() => {
  failing.clear();
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      const reply = (b: unknown) => new Response(JSON.stringify(b), { status: 200 });
      for (const f of failing)
        if (url.includes(f))
          return new Response(JSON.stringify({ detail: `${f} timed out` }), { status: 504 });
      if (url.includes('/map/snapshot'))
        return reply({ at: 1, receiver_lat: 52, receiver_lon: 21, aircraft: [AC] });
      if (url.includes('/map/heatmap')) return reply({ points: [] });
      if (url.includes('/map/coverage')) return reply({ polygon: [] });
      return reply({});
    }),
  );
});
afterEach(() => vi.unstubAllGlobals());

function open() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <TooltipProvider>
          <MapPage />
        </TooltipProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe('Map overlay errors (A2612-64)', () => {
  it.each(['heatmap', 'coverage'])('a failed %s says so while it is switched on', async (layer) => {
    failing.add(`map/${layer}`);
    open();
    expect(screen.queryByTestId(`map-${layer}-error`)).toBeNull();
    fireEvent.click(screen.getByTestId(`map-toggle-${layer}`));
    expect((await screen.findByTestId(`map-${layer}-error`)).textContent).toContain('timed out');
    fireEvent.click(screen.getByTestId(`map-toggle-${layer}`));
    await waitFor(() => expect(screen.queryByTestId(`map-${layer}-error`)).toBeNull());
  });

  it('several messages stand under each other in one box', async () => {
    failing.add('map/heatmap').add('map/coverage');
    open();
    fireEvent.click(screen.getByTestId('map-toggle-heatmap'));
    fireEvent.click(screen.getByTestId('map-toggle-coverage'));
    const heat = await screen.findByTestId('map-heatmap-error');
    const cov = await screen.findByTestId('map-coverage-error');
    expect(heat.parentElement).toBe(cov.parentElement);
  });
});

describe('Aircraft list on the map (A2612-67)', () => {
  it('each aircraft has a button that opens its details', async () => {
    open();
    fireEvent.click(screen.getByTestId('map-toggle-list'));
    const row = await screen.findByTestId('map-list-row-7');
    const button = within(row).getByRole('button', { name: /abc123/ });
    expect(button.tagName).toBe('BUTTON');
    button.focus();
    expect(document.activeElement).toBe(button);
    fireEvent.click(button);
    expect((await screen.findByTestId('aircraft-detail')).textContent).toContain('X-TEST');
  });
});

describe('Map height (A2612-69)', () => {
  it('fills what the nav leaves, at the height that App measured', () => {
    open();
    expect(screen.getByTestId('page-map').className).toContain(
      'h-[calc(100dvh-var(--rsbs-nav-h))]',
    );
  });
});
