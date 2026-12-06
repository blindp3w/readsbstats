/**
 * A2612-09 — the HIST date picker's lower bound (`histMinSec`, passed from
 * pages/Map.tsx to the command bar) must sit one margin inside the server's
 * history limit, like the scrubber and the clamps. Otherwise the picker offers
 * (and the page then sends) an `at` the server rejects with HTTP 400.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';

const captured: { props: Record<string, unknown> | null } = { props: null };

vi.mock('@/components/map/MapCommandBar', () => ({
  MapCommandBar: (props: Record<string, unknown>) => {
    captured.props = props;
    return null;
  },
}));
vi.mock('@/hooks/useMapSettings', () => ({
  useMapSettings: () => ({ maxRewindHours: 24, maxRewindSec: 24 * 3600 }),
}));

import MapPage from '@/pages/Map';

beforeEach(() => {
  captured.props = null;
  vi.stubGlobal(
    'fetch',
    vi.fn(async () => new Response(JSON.stringify({}), { status: 200 })),
  );
});
afterEach(() => {
  vi.unstubAllGlobals();
});

describe('Map page HIST date-picker bounds (A2612-09)', () => {
  it('histMinSec is nowSec - (maxRewindSec - 60)', () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter>
          <MapPage />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    const p = captured.props!;
    expect(p).not.toBeNull();
    expect(p.histMaxSec).toBeTypeOf('number');
    expect((p.histMaxSec as number) - (p.histMinSec as number)).toBe(24 * 3600 - 60);
  });
});
