/**
 * A2612-08: App.tsx applies the server's time_format on EVERY boot (not only
 * when localStorage is empty), caches it as the seed, and never writes the
 * explicit-override key.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest';
import { render, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';
import App from '@/App';
import {
  getClockFormat,
  useClockStore,
  CLOCK_FORMAT_OVERRIDE_KEY,
  CLOCK_FORMAT_SEED_KEY,
} from '@/store/clockFormat';

vi.mock('@/components/Nav', () => ({ Nav: () => null }));

function stubSettings(time_format: string) {
  globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
    const url = typeof input === 'string' ? input : input.toString();
    const body = url.includes('/api/settings') ? { time_format } : {};
    return new Response(JSON.stringify(body), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });
  }) as unknown as typeof fetch;
}

function renderApp() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <App />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  localStorage.clear();
  useClockStore.setState({ clockFormat: '24h' });
});

describe('App clock-format seeding (A2612-08)', () => {
  it('a changed server time_format wins over a previously cached seed', async () => {
    localStorage.setItem(CLOCK_FORMAT_SEED_KEY, '24h');
    stubSettings('12h');
    renderApp();
    await waitFor(() => expect(getClockFormat()).toBe('12h'));
    expect(localStorage.getItem(CLOCK_FORMAT_SEED_KEY)).toBe('12h');
    expect(localStorage.getItem(CLOCK_FORMAT_OVERRIDE_KEY)).toBeNull();
  });

  it('an explicit override still wins over the server value', async () => {
    localStorage.setItem(CLOCK_FORMAT_OVERRIDE_KEY, '24h');
    useClockStore.setState({ clockFormat: '24h' });
    stubSettings('12h');
    renderApp();
    await waitFor(() => expect(localStorage.getItem(CLOCK_FORMAT_SEED_KEY)).toBe('12h'));
    expect(getClockFormat()).toBe('24h');
  });
});
