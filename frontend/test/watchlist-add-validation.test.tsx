/**
 * Audit 17: the Watchlist add-form is the only CRUD surface in the SPA. Pin the
 * client-side ICAO-hex validation so a malformed value is rejected locally and
 * never POSTed (the mutation path was previously untested).
 */
import { describe, it, expect, beforeEach, vi } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';
import { TooltipProvider } from '@/components/ui/Tooltip';
import WatchlistPage from '@/pages/Watchlist';

function renderPage() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  return render(
    <QueryClientProvider client={qc}>
      <TooltipProvider delayDuration={0}>
        <MemoryRouter>
          <WatchlistPage />
        </MemoryRouter>
      </TooltipProvider>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  globalThis.localStorage.clear();
});

describe('Watchlist add-form ICAO validation', () => {
  it('rejects a non-hex ICAO value client-side and does not POST', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input.toString();
      const body = url.includes('/api/watchlist') ? { entries: [] } : {};
      return new Response(JSON.stringify(body), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    });
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    renderPage();

    // Default match type is ICAO hex; enter a 6-char but non-hex value.
    const input = await screen.findByTestId('watchlist-value');
    fireEvent.change(input, { target: { value: 'NOTHEX' } });
    fireEvent.submit(screen.getByTestId('watchlist-add-form'));

    const err = await screen.findByTestId('watchlist-form-error');
    expect(err.textContent).toContain('6 hexadecimal');

    // No mutating request was made — only GET fetches are allowed through.
    const mutating = fetchMock.mock.calls.filter(([, init]) => {
      const m = (init as RequestInit | undefined)?.method;
      return m != null && m.toUpperCase() !== 'GET';
    });
    expect(mutating.length).toBe(0);
  });
});

// A2612-45: the accepted path — exact request the add-form sends.
describe('Watchlist add-form POST', () => {
  function stub() {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input.toString();
      const method = (init?.method ?? 'GET').toUpperCase();
      let body: unknown = {};
      if (url.includes('/api/watchlist')) {
        body =
          method === 'POST'
            ? {
                id: 9,
                match_type: 'icao',
                value: '3c4b17',
                label: null,
                created_at: 0,
                airborne: false,
              }
            : { entries: [] };
      }
      return new Response(JSON.stringify(body), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    });
    globalThis.fetch = fetchMock as unknown as typeof fetch;
    return fetchMock;
  }
  const posts = (m: ReturnType<typeof stub>) =>
    m.mock.calls.filter(([, init]) => (init?.method ?? 'GET').toUpperCase() === 'POST');

  it('POSTs one JSON entry with a null label and the CSRF header', async () => {
    const fetchMock = stub();
    renderPage();
    fireEvent.change(await screen.findByTestId('watchlist-value'), { target: { value: '3c4b17' } });
    fireEvent.submit(screen.getByTestId('watchlist-add-form'));

    await waitFor(() => expect(posts(fetchMock).length).toBe(1));
    const [url, init] = posts(fetchMock)[0];
    expect(String(url)).toMatch(/\/api\/watchlist$/);
    expect(JSON.parse(String(init!.body))).toEqual({
      match_type: 'icao',
      value: '3c4b17',
      label: null,
    });
    const headers = new Headers(init!.headers);
    expect(headers.get('X-Requested-With')).toBe('XMLHttpRequest');
    expect(headers.get('Content-Type')).toBe('application/json');
  });

  it('trims value and label and sends the label when given', async () => {
    const fetchMock = stub();
    renderPage();
    fireEvent.change(await screen.findByTestId('watchlist-value'), {
      target: { value: '  3C4B17 ' },
    });
    fireEvent.change(screen.getByTestId('watchlist-label'), { target: { value: '  My jet ' } });
    fireEvent.submit(screen.getByTestId('watchlist-add-form'));

    await waitFor(() => expect(posts(fetchMock).length).toBe(1));
    expect(JSON.parse(String(posts(fetchMock)[0][1]!.body))).toEqual({
      match_type: 'icao',
      value: '3C4B17',
      label: 'My jet',
    });
  });

  it.each([['3c4b1'], ['3c4b177']])(
    'rejects %s (not exactly 6 hex chars) without POSTing',
    async (v) => {
      const fetchMock = stub();
      renderPage();
      fireEvent.change(await screen.findByTestId('watchlist-value'), { target: { value: v } });
      fireEvent.submit(screen.getByTestId('watchlist-add-form'));
      const err = await screen.findByTestId('watchlist-form-error');
      expect(err.textContent).toContain('6 hexadecimal');
      expect(posts(fetchMock).length).toBe(0);
    },
  );
});
