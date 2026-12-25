/**
 * A2612-58 / A2612-63: Stats and Gallery while the server is still computing
 * (503) and when loading failed. A failure must never look like "0 flights".
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { act, render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';
import { TooltipProvider } from '@/components/ui/Tooltip';
import StatsPage from '@/pages/Stats';
import GalleryPage from '@/pages/Gallery';

type Answer = { status: number; body: unknown };
const BUSY: Answer = { status: 503, body: { detail: 'Still computing, try again shortly' } };
const TOO_SLOW: Answer = {
  status: 504,
  body: { detail: 'This view takes too long to compute' },
};
const BROKEN: Answer = { status: 500, body: { detail: 'boom' } };

let answers: Record<string, Answer[]>; // the last one repeats
let calls: Record<string, number>;

beforeEach(() => {
  vi.useFakeTimers();
  globalThis.localStorage.clear();
  answers = {};
  calls = {};
  globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
    const path = String(input)
      .split('?')[0]
      .replace(/^.*\/api\//, '');
    calls[path] = (calls[path] ?? 0) + 1;
    const queue = answers[path] ?? [{ status: 200, body: {} }];
    const a = queue.length > 1 ? queue.shift()! : queue[0];
    return new Response(JSON.stringify(a.body), { status: a.status });
  }) as unknown as typeof fetch;
});
afterEach(() => vi.useRealTimers());

const wait = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));

function show(page: React.ReactElement, route = '/') {
  // `retry: 1` is the app default from main.tsx.
  const qc = new QueryClient({ defaultOptions: { queries: { retry: 1, gcTime: 0 } } });
  return render(
    <QueryClientProvider client={qc}>
      <TooltipProvider delayDuration={0}>
        <MemoryRouter initialEntries={[route]}>{page}</MemoryRouter>
      </TooltipProvider>
    </QueryClientProvider>,
  );
}

const PAGES = [
  { name: 'Stats', page: <StatsPage />, path: 'stats' },
  { name: 'Gallery', page: <GalleryPage />, path: 'aircraft/flagged' },
];

const OK: Record<string, unknown> = {
  stats: {
    total_flights: 4321,
    unique_aircraft: 1,
    unique_airlines: 1,
    total_positions: 1,
    military_flights: 0,
    interesting_flights: 0,
    anonymous_flights: 0,
    source_breakdown: { adsb: 90, mlat: 10, other: 0 },
  },
  'aircraft/flagged': { total: 0, aircraft: [] },
};

describe.each(PAGES)('$name: heavy query states', ({ page, path }) => {
  it('says it is still computing, keeps asking, then shows the data', async () => {
    answers[path] = [BUSY, BUSY, BUSY, { status: 200, body: OK[path] }];
    show(page);
    await wait(100);
    expect(screen.getByTestId('still-computing')).toBeInTheDocument();
    expect(screen.queryByTestId('load-failed')).toBeNull();
    await wait(20_000);
    expect(calls[path]).toBe(4);
    expect(screen.queryByTestId('still-computing')).toBeNull();
    expect(screen.queryByTestId('load-failed')).toBeNull();
  });

  it('gives up after a while and offers another try', async () => {
    answers[path] = [BUSY];
    show(page);
    await wait(10 * 60_000);
    const seen = calls[path];
    expect(seen).toBeGreaterThan(5);
    expect(seen).toBeLessThan(30);
    expect(screen.getByTestId('load-failed')).toBeInTheDocument();
    answers[path] = [{ status: 200, body: OK[path] }];
    act(() => screen.getByRole('button', { name: 'Try again' }).click());
    await wait(100);
    expect(calls[path]).toBe(seen + 1);
    expect(screen.queryByTestId('load-failed')).toBeNull();
  });

  it.each([
    [BROKEN, 'HTTP 500: boom'],
    [TOO_SLOW, 'HTTP 504: This view takes too long to compute'],
  ])('other errors are retried once, not for minutes: %#', async (answer, text) => {
    answers[path] = [answer];
    show(page);
    await wait(30_000);
    expect(calls[path]).toBe(2);
    expect(screen.getByTestId('load-failed')).toHaveTextContent(text);
  });
});

describe('Stats after a failed load', () => {
  it('shows no zeros and no empty charts, but keeps records and polar range', async () => {
    answers.stats = [BROKEN];
    show(<StatsPage />);
    await wait(30_000);
    for (const id of [
      'kpi-flights',
      'kpi-unique-aircraft',
      'kpi-positions',
      'stats-hourly-card',
      'stats-daily-card',
      'stats-heatmap-card',
    ]) {
      expect(screen.queryByTestId(id), id).toBeNull();
    }
    expect(screen.queryByText('No flights in this window.')).toBeNull();
    expect(screen.queryByRole('link', { name: 'Activity' })).toBeNull(); // no anchor to nothing
    expect(screen.getByTestId('stats-records-card')).toBeInTheDocument();
    expect(screen.getByTestId('stats-polar-card')).toBeInTheDocument();
  });

  it('says so when records or polar range failed', async () => {
    answers.stats = [{ status: 200, body: OK.stats }];
    answers['stats/records'] = [BROKEN];
    answers['stats/polar'] = [BROKEN];
    show(<StatsPage />);
    await wait(30_000);
    expect(screen.getByTestId('kpi-flights')).toHaveTextContent('4,321');
    expect(screen.getByTestId('stats-records-card')).toHaveTextContent('Failed to load');
    expect(screen.getByTestId('stats-polar-card')).toHaveTextContent('Failed to load');
  });
});
