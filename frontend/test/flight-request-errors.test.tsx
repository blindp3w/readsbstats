/**
 * A2612-64: a failed positions request on the Flight page is an error, not
 * "no data".
 */
import { describe, it, expect, vi } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, Routes, Route } from 'react-router-dom';
import { TooltipProvider } from '@/components/ui/Tooltip';
import FlightPage from '@/pages/Flight';

const DETAIL = {
  flight: {
    id: 1,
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
    max_alt_baro: 41000,
    max_gs: 521,
    max_distance_nm: 312,
    total_positions: 250,
    adsb_positions: 250,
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
};

function stub(answers: { chart?: 'fail' | 'hang'; page?: 'fail' | 'hang' }) {
  globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
    const path = String(input).split('?')[0];
    const reply = (kind: 'fail' | 'hang' | undefined, body: unknown) => {
      if (kind === 'hang') return new Promise<Response>(() => {});
      return new Response(JSON.stringify(kind === 'fail' ? { detail: 'query timed out' } : body), {
        status: kind === 'fail' ? 504 : 200,
      });
    };
    const empty = { total: 0, limit: 2000, offset: 0, target: 2000, positions: [] };
    if (path.endsWith('/positions/chart')) return reply(answers.chart, empty);
    if (path.endsWith('/positions')) return reply(answers.page, empty);
    if (path.endsWith('/photo')) return reply(undefined, null);
    if (path.endsWith('/flights/1')) return reply(undefined, DETAIL);
    return reply(undefined, {});
  }) as unknown as typeof fetch;
}

async function open() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <TooltipProvider>
        <MemoryRouter initialEntries={['/flight/1']}>
          <Routes>
            <Route path="/flight/:id" element={<FlightPage />} />
          </Routes>
        </MemoryRouter>
      </TooltipProvider>
    </QueryClientProvider>,
  );
  await screen.findByTestId('flight-positions-card');
}
const card = (name: string) => screen.getByTestId(`flight-${name}-card`);

describe('Flight page: failed position requests (A2612-64)', () => {
  it('a failed track is an error and not a missing profile', async () => {
    stub({ chart: 'fail' });
    await open();
    expect((await within(card('map')).findByRole('alert')).textContent).toContain(
      'query timed out',
    );
    // Said once: the profile card names the reason, but is not a second alert.
    expect(card('profile').textContent).toContain('track could not be loaded');
    expect(within(card('profile')).queryByRole('alert')).toBeNull();
    expect(card('profile').textContent).not.toContain('no altitude / speed data');
    expect(within(card('positions')).queryByRole('alert')).toBeNull();
  });

  it('a failed position log is an error, without a count of 0', async () => {
    stub({ page: 'fail' });
    await open();
    expect((await within(card('positions')).findByRole('alert')).textContent).toContain(
      'query timed out',
    );
    expect(card('positions').textContent).not.toContain('No positions recorded');
    expect(card('positions').textContent).not.toContain('(0)');
    expect(within(card('map')).queryByRole('alert')).toBeNull();
  });

  it('a track that is still loading is not "no data"', async () => {
    stub({ chart: 'hang', page: 'hang' });
    await open();
    expect(card('profile').textContent).not.toContain('no altitude / speed data');
    expect(card('positions').textContent).not.toContain('(0)');
  });

  it('an empty answer still says that there is no data', async () => {
    stub({});
    await open();
    await waitFor(() => expect(card('positions').textContent).toContain('Position log (0)'));
    await waitFor(() => expect(card('profile').textContent).toContain('no altitude / speed data'));
  });
});
