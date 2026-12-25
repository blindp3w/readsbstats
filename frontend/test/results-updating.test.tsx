/**
 * A2612-65 / A2612-66: History and Gallery keep the old rows while a new filter
 * loads, but say so; History sends one request per pause in typing, and drops
 * the request a newer filter has replaced.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest';
import { render, fireEvent, waitFor, screen, act } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, useSearchParams } from 'react-router-dom';
import { TooltipProvider } from '@/components/ui/Tooltip';
import Gallery from '@/pages/Gallery';
import History from '@/pages/History';

interface Pending {
  url: string;
  signal: AbortSignal | null | undefined;
  answer: (total: number) => void;
}
let pending: Pending[] = [];

const json = (b: unknown) =>
  new Response(JSON.stringify(b), { status: 200, headers: { 'Content-Type': 'application/json' } });

const FLIGHT = {
  id: 1,
  icao_hex: 'aabb01',
  callsign: 'TEST',
  registration: 'X-TEST',
  aircraft_type: 'A320',
  flags: 0,
  primary_source: 'adsb',
  first_seen: 1_700_000_000,
  last_seen: 1_700_000_060,
  duration_sec: 60,
  max_alt_baro: 10000,
  max_gs: 400,
  max_distance_nm: 50,
  total_positions: 100,
};
const AIRCRAFT = {
  icao_hex: 'aabb01',
  registration: 'X-TEST',
  aircraft_type: 'A320',
  type_desc: null,
  flags: 1,
  flight_count: 3,
  first_seen: 1,
  last_seen: 2,
  thumbnail_url: null,
  large_url: null,
  link_url: null,
  photographer: null,
  is_type_photo: false,
  country: null,
};

beforeEach(() => {
  pending = [];
  globalThis.localStorage.clear();
  globalThis.fetch = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (!url.includes('/api/flights?') && !url.includes('/api/aircraft/flagged?'))
      return Promise.resolve(json({}));
    return new Promise<Response>((resolve) => {
      pending.push({
        url,
        signal: init?.signal,
        answer: (total) =>
          resolve(json({ total, limit: 100, offset: 0, flights: [FLIGHT], aircraft: [AIRCRAFT] })),
      });
    });
  }) as unknown as typeof fetch;
});

function Probe() {
  const [params] = useSearchParams();
  return <span data-testid="probe">{params.toString()}</span>;
}

function renderPage(page: React.ReactNode, route: string) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[route]}>
        <TooltipProvider>
          {page}
          <Probe />
        </TooltipProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const params = (i: number) => new URLSearchParams(pending.at(i)!.url.split('?')[1]);
const pause = (ms: number) => act(() => new Promise<void>((r) => setTimeout(r, ms)));

describe('Gallery while a new filter loads (A2612-65)', () => {
  it('marks the old cards as out of date until the new ones arrive', async () => {
    renderPage(<Gallery />, '/gallery');
    await waitFor(() => expect(pending).toHaveLength(1));
    act(() => pending[0].answer(7));
    await screen.findByTestId('gallery-grid');
    const results = screen.getByTestId('gallery-results');
    expect(results.getAttribute('aria-busy')).toBe('false');
    expect(screen.getByTestId('page-gallery').textContent).toContain('7 matching');

    fireEvent.click(screen.getByTestId('gallery-filter-military'));
    await waitFor(() => expect(pending).toHaveLength(2));
    expect(screen.getByTestId('gallery-grid')).toBeTruthy();
    expect(results.getAttribute('aria-busy')).toBe('true');
    expect(screen.getByTestId('page-gallery').textContent).toContain('Updating…');
    expect(screen.getByTestId('page-gallery').textContent).not.toContain('7 matching');

    act(() => pending[1].answer(2));
    await waitFor(() => expect(results.getAttribute('aria-busy')).toBe('false'));
    expect(screen.getByTestId('page-gallery').textContent).toContain('2 matching');
    expect(screen.getByTestId('page-gallery').textContent).not.toContain('Updating…');
  });
});

describe('History while a filter changes (A2612-65, A2612-66)', () => {
  async function openHistory(route = '/history') {
    renderPage(<History />, route);
    await waitFor(() => expect(pending).toHaveLength(1));
    act(() => pending[0].answer(7));
    await screen.findByTestId('flights-table');
    fireEvent.click(screen.getByTestId('history-advanced-trigger'));
    return (await screen.findByTestId('history-filter-callsign')) as HTMLInputElement;
  }
  const type = (input: HTMLInputElement, value: string) =>
    fireEvent.change(input, { target: { value } });

  it('sends one request per pause, with the URL following every key', async () => {
    const input = await openHistory('/history?offset=100');
    for (const v of ['L', 'LO', 'LOT']) {
      type(input, v);
      expect(screen.getByTestId('probe').textContent).toBe(`callsign=${v}`);
      await pause(50);
    }
    // Not even one with the old text and the page already reset.
    expect(pending).toHaveLength(1);
    await waitFor(() => expect(pending).toHaveLength(2));
    expect(params(1).get('callsign')).toBe('LOT');
    expect(params(1).get('offset')).toBe('0');
    await pause(400);
    expect(pending).toHaveLength(2);
  });

  it('says that the rows are out of date from the first key on', async () => {
    const input = await openHistory();
    const results = screen.getByTestId('history-results');
    expect(results.getAttribute('aria-busy')).toBe('false');
    expect(screen.getByTestId('page-history').textContent).toContain('7 flights match');

    type(input, 'LOT');
    expect(results.getAttribute('aria-busy')).toBe('true');
    expect(screen.getByTestId('flights-row-1')).toBeTruthy();
    expect(screen.getByTestId('page-history').textContent).toContain('Updating…');
    expect(screen.getByTestId('page-history').textContent).not.toContain('7 flights match');

    await waitFor(() => expect(pending).toHaveLength(2));
    expect(results.getAttribute('aria-busy')).toBe('true');
    act(() => pending[1].answer(3));
    await waitFor(() => expect(results.getAttribute('aria-busy')).toBe('false'));
    expect(screen.getByTestId('page-history').textContent).toContain('3 flights match');
  });

  it('does not delay the other filters', async () => {
    await openHistory();
    fireEvent.click(screen.getByTestId('flights-sort-callsign'));
    await pause(50);
    expect(pending).toHaveLength(2);
    expect(params(1).get('sort_by')).toBe('callsign');
  });

  it('drops the request that a newer filter replaced', async () => {
    const input = await openHistory();
    type(input, 'LOT');
    await waitFor(() => expect(pending).toHaveLength(2));
    expect(pending[1].signal?.aborted).toBe(false);
    type(input, 'RYR');
    await waitFor(() => expect(pending).toHaveLength(3));
    expect(pending[1].signal?.aborted).toBe(true);
    expect(pending[2].signal?.aborted).toBe(false);
  });

  it('exports the filters as typed, without waiting', async () => {
    const input = await openHistory();
    type(input, 'LOT');
    expect(screen.getByTestId('history-export-csv').getAttribute('href')).toContain('callsign=LOT');
  });
});
