/**
 * A2612-45: the Stats page defaults to a 7-day window (useRange('7d')); the
 * hook's own default is 24h, so a regression to the hook default would silently
 * shrink the page to one day. Asserts the raw /api/stats request.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest';
import { render, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, Routes, Route } from 'react-router-dom';
import { TooltipProvider } from '@/components/ui/Tooltip';
import StatsPage from '@/pages/Stats';

let urls: string[] = [];

beforeEach(() => {
  urls = [];
  globalThis.localStorage.clear();
  globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
    const url = typeof input === 'string' ? input : input.toString();
    urls.push(url);
    // The page tolerates an empty payload (error/empty states); only the request matters.
    return new Response(JSON.stringify({ ok: true }), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });
  }) as unknown as typeof fetch;
});

function renderPage(route: string) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  return render(
    <QueryClientProvider client={qc}>
      <TooltipProvider delayDuration={0}>
        <MemoryRouter initialEntries={[route]}>
          <Routes>
            <Route path="/" element={<StatsPage />} />
          </Routes>
        </MemoryRouter>
      </TooltipProvider>
    </QueryClientProvider>,
  );
}

const statsRequest = () => urls.find((u) => /\/api\/stats\?/.test(u));

describe('Stats default range (A2612-45)', () => {
  it('with no ?range the stats request spans exactly 7 days, ending now (5-min bucket)', async () => {
    const before = Math.floor(Date.now() / 1000);
    renderPage('/');
    await waitFor(() => expect(statsRequest()).toBeDefined());
    const p = new URLSearchParams(statsRequest()!.split('?')[1]);
    const from = Number(p.get('from'));
    const to = Number(p.get('to'));
    expect(to - from).toBe(7 * 86400);
    // `to` is quantised down to a 5-minute bucket: within (now - 300 s, now].
    expect(to).toBeLessThanOrEqual(before + 1);
    expect(to).toBeGreaterThan(before - 301);
  });

  it('an explicit ?range=24h still narrows it to one day', async () => {
    renderPage('/?range=24h');
    await waitFor(() => expect(statsRequest()).toBeDefined());
    const p = new URLSearchParams(statsRequest()!.split('?')[1]);
    expect(Number(p.get('to')) - Number(p.get('from'))).toBe(86400);
  });

  it('?range=all sends no from/to', async () => {
    renderPage('/?range=all');
    await waitFor(() => expect(urls.some((u) => /\/api\/stats(\?|$)/.test(u))).toBe(true));
    const u = urls.find((x) => /\/api\/stats(\?|$)/.test(x))!;
    expect(u).not.toContain('from=');
    expect(u).not.toContain('to=');
  });
});
