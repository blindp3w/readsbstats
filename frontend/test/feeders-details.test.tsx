/**
 * A2612-10: the Feeders page renders the per-feeder `details` the API sends as
 * [key, value] pairs (readsb / FR24 / PiAware / MLAT). Values may be numbers.
 * Native <details>, open from `sm` up, collapsed on mobile.
 */
import { describe, it, expect, afterEach, vi } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';
import FeedersPage from '@/pages/Feeders';
import { SM_QUERY } from '@/hooks/useIsMobile';
import { useUnitsStore } from '@/store/units';

const realMatchMedia = window.matchMedia;

function stubMatchMedia(sm: boolean) {
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    writable: true,
    value: (query: string) => ({
      matches: sm && query === SM_QUERY,
      media: query,
      onchange: null,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
      dispatchEvent: () => false,
    }),
  });
}

afterEach(() => {
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    writable: true,
    value: realMatchMedia,
  });
});

function stubFeeders(feeders: unknown[]) {
  globalThis.fetch = vi.fn(
    async () =>
      new Response(JSON.stringify({ feeders, has_feeders: feeders.length > 0 }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
  ) as unknown as typeof fetch;
}

function renderPage() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <FeedersPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const READSB = {
  name: 'readsb',
  unit: 'readsb.service',
  systemd: 'active',
  port_status: 'open',
  overall: 'ok',
  details: [
    ['Aircraft tracked', '42'],
    ['Messages/s', '1234'],
    ['Max range', '215.3'],
  ],
};
const FR24 = {
  name: 'fr24',
  unit: 'fr24feed.service',
  systemd: 'active',
  overall: 'ok',
  details: [
    ['Version', '1.0.48'],
    ['FR24 link', 'connected'],
    ['Aircraft tracked', 17], // numeric value
  ],
};

describe('Feeders page details (A2612-10)', () => {
  it('renders readsb and fr24 key/value pairs, including a numeric value', async () => {
    stubMatchMedia(true);
    stubFeeders([READSB, FR24]);
    renderPage();
    const r = await screen.findByTestId('feeders-details-readsb');
    expect(within(r).getByText('Aircraft tracked')).toBeTruthy();
    expect(within(r).getByText('42')).toBeTruthy();
    expect(within(r).getByText('Messages/s')).toBeTruthy();
    expect(within(r).getByText('1234')).toBeTruthy();
    const f = screen.getByTestId('feeders-details-fr24');
    expect(within(f).getByText('FR24 link')).toBeTruthy();
    expect(within(f).getByText('connected')).toBeTruthy();
    expect(within(f).getByText('17')).toBeTruthy();
  });

  it.each([
    ['aeronautical', '215.3 nm'],
    ['metric', '398.7 km'],
    ['imperial', '247.8 mi'],
  ] as const)('shows Max range in %s units', async (units, text) => {
    stubMatchMedia(true);
    stubFeeders([READSB]);
    useUnitsStore.setState({ units });
    try {
      renderPage();
      const r = await screen.findByTestId('feeders-details-readsb');
      expect(within(r).getByText(text)).toBeTruthy();
    } finally {
      useUnitsStore.setState({ units: 'metric' });
    }
  });

  it('shows a Max range that is not a number as it came', async () => {
    stubMatchMedia(true);
    stubFeeders([{ ...READSB, details: [['Max range', 'n/a']] }]);
    renderPage();
    const r = await screen.findByTestId('feeders-details-readsb');
    expect(within(r).getByText('n/a')).toBeTruthy();
  });

  it('details row spans the whole table and sits under its feeder row', async () => {
    stubMatchMedia(true);
    stubFeeders([READSB]);
    renderPage();
    const row = await screen.findByTestId('feeders-details-readsb');
    expect(row.tagName).toBe('TR');
    expect(row.querySelector('td')!.getAttribute('colspan')).toBe('5');
    expect(row.previousElementSibling).toBe(screen.getByTestId('feeders-row-readsb'));
  });

  it('is open from sm up and collapsed below it', async () => {
    stubMatchMedia(true);
    stubFeeders([READSB]);
    const { unmount } = renderPage();
    const wide = await screen.findByTestId('feeders-details-readsb');
    expect(wide.querySelector('details')!.open).toBe(true);
    unmount();

    stubMatchMedia(false);
    renderPage();
    const narrow = await screen.findByTestId('feeders-details-readsb');
    expect(narrow.querySelector('details')!.open).toBe(false);
  });

  it('renders no details row for empty or missing details', async () => {
    stubMatchMedia(true);
    stubFeeders([
      { ...READSB, name: 'empty', unit: 'a.service', details: [] },
      { ...READSB, name: 'missing', unit: 'b.service', details: undefined },
    ]);
    renderPage();
    await screen.findByTestId('feeders-row-empty');
    expect(screen.getByTestId('feeders-row-missing')).toBeTruthy();
    expect(screen.queryByTestId('feeders-details-empty')).toBeNull();
    expect(screen.queryByTestId('feeders-details-missing')).toBeNull();
  });
});
