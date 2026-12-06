/**
 * A2612-45: the Gallery's /api/aircraft/flagged query (page size, sort default,
 * offset handling) and the URL it writes back when the flag filter / sort change.
 * Records FULL request URLs so the query string is asserted, not just the route.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest';
import { render, fireEvent, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, useSearchParams } from 'react-router-dom';
import { TooltipProvider } from '@/components/ui/Tooltip';
import Gallery from '@/pages/Gallery';

let urls: string[] = [];

beforeEach(() => {
  urls = [];
  globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
    const url = typeof input === 'string' ? input : String(input);
    urls.push(url);
    return new Response(JSON.stringify({ total: 500, aircraft: [] }), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });
  }) as unknown as typeof fetch;
});

function SearchProbe() {
  const [params] = useSearchParams();
  return <span data-testid="probe-params">{params.toString()}</span>;
}

function renderGallery(route = '/gallery') {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[route]}>
        <TooltipProvider>
          <Gallery />
          <SearchProbe />
        </TooltipProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const flaggedUrls = () => urls.filter((u) => u.includes('/api/aircraft/flagged?'));
const last = () => new URLSearchParams(flaggedUrls().at(-1)!.split('?')[1]);

describe('Gallery flagged query (A2612-45)', () => {
  it('default request: sort_by=last_seen, limit=60, offset=0, no flags', async () => {
    renderGallery();
    await waitFor(() => expect(flaggedUrls().length).toBeGreaterThan(0));
    const p = last();
    expect(p.get('sort_by')).toBe('last_seen');
    expect(p.get('limit')).toBe('60');
    expect(p.get('offset')).toBe('0');
    expect(p.has('flags')).toBe(false);
  });

  it('forwards flags, sort_by and offset from the URL', async () => {
    renderGallery('/gallery?flags=military&sort_by=flight_count&offset=120');
    await waitFor(() => expect(flaggedUrls().length).toBeGreaterThan(0));
    const p = last();
    expect(p.get('flags')).toBe('military');
    expect(p.get('sort_by')).toBe('flight_count');
    expect(p.get('offset')).toBe('120');
  });

  it('changing the flag filter resets offset', async () => {
    const { getByTestId, findByTestId } = renderGallery('/gallery?offset=120');
    fireEvent.click(await findByTestId('gallery-filter-military'));
    await waitFor(() => {
      expect(getByTestId('probe-params').textContent).toBe('flags=military');
    });
    await waitFor(() => {
      const p = last();
      expect(p.get('flags')).toBe('military');
      expect(p.get('offset')).toBe('0');
    });
  });

  it('changing the sort resets offset; picking the default sort drops sort_by from the URL', async () => {
    const { getByTestId, findByTestId } = renderGallery('/gallery?offset=120');
    fireEvent.click(await findByTestId('gallery-sort'));
    fireEvent.click(await findByTestId('gallery-sort-flight_count'));
    await waitFor(() => {
      expect(getByTestId('probe-params').textContent).toBe('sort_by=flight_count');
    });
    await waitFor(() => {
      const p = last();
      expect(p.get('sort_by')).toBe('flight_count');
      expect(p.get('offset')).toBe('0');
    });

    // the popover stays open after a pick
    fireEvent.click(await findByTestId('gallery-sort-last_seen'));
    await waitFor(() => {
      expect(getByTestId('probe-params').textContent).toBe('');
    });
    await waitFor(() => expect(last().get('sort_by')).toBe('last_seen'));
  });

  it('paging advances by the page size (60) and page 1 drops offset from the URL', async () => {
    const { getByTestId, findByTestId } = renderGallery();
    fireEvent.click(await findByTestId('pagination-next'));
    await waitFor(() => {
      expect(getByTestId('probe-params').textContent).toBe('offset=60');
    });
    await waitFor(() => expect(last().get('offset')).toBe('60'));
    fireEvent.click(getByTestId('pagination-prev'));
    await waitFor(() => {
      expect(getByTestId('probe-params').textContent).toBe('');
    });
    await waitFor(() => expect(last().get('offset')).toBe('0'));
  });
});
