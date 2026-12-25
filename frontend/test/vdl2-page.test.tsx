/**
 * VDL2 / ACARS page + nav capability gating.
 *
 * The feature is opt-in: the nav item and page content appear only when
 * /api/settings reports vdl2_enabled. Verifies the feed renders, the disabled
 * notice shows when off, and the nav link follows the capability flag.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest';
import { render, waitFor, fireEvent, act } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';
import { TooltipProvider } from '@/components/ui/Tooltip';
import Vdl2Page from '@/pages/Vdl2';
import { Nav } from '@/components/Nav';
import { Vdl2StatsCard } from '@/components/stats/Vdl2StatsCard';

interface StubResponses {
  vdl2_enabled?: boolean;
  available?: boolean;
  messages?: unknown[];
  stats?: { total: number; last_hour: number; aircraft: number };
}

function stubFetch(r: StubResponses) {
  globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
    const url = typeof input === 'string' ? input : ((input as Request).url ?? String(input));
    let body: unknown = {};
    const available = r.available ?? r.vdl2_enabled ?? false;
    if (url.includes('/api/settings')) body = { vdl2_enabled: r.vdl2_enabled ?? false };
    else if (url.includes('/api/health'))
      body = { status: 'ok', vdl2: { enabled: r.vdl2_enabled ?? false, available } };
    else if (url.includes('/api/vdl2/stats'))
      body = r.stats ?? { total: 0, last_hour: 0, aircraft: 0 };
    else if (url.includes('/api/vdl2/messages'))
      body = { messages: r.messages ?? [], next_before_id: null };
    else if (url.includes('/api/live')) body = { count: 0, aircraft: [] };
    return new Response(JSON.stringify(body), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });
  }) as unknown as typeof fetch;
}

function newClient() {
  return new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
}

function renderPage() {
  // TooltipProvider: message rows wrap known-label badges in a tooltip, and
  // Radix Tooltip.Root throws when rendered without a provider.
  return render(
    <QueryClientProvider client={newClient()}>
      <MemoryRouter initialEntries={['/vdl2']}>
        <TooltipProvider delayDuration={0}>
          <Vdl2Page />
        </TooltipProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  globalThis.localStorage.clear();
});

describe('Vdl2 page', () => {
  // A2611-44 — the debounce writes qInput.trim() to the URL; the render-phase
  // resync must not copy that trimmed value back over what the user typed.
  it('keeps a trailing space typed in the search box after the debounce fires', async () => {
    stubFetch({ vdl2_enabled: true });
    const { findByTestId } = renderPage();
    const input = (await findByTestId('vdl2-search')) as HTMLInputElement;
    fireEvent.change(input, { target: { value: 'gate ' } });
    expect(input.value).toBe('gate ');
    await new Promise((r) => setTimeout(r, 450)); // > 300 ms debounce, URL updated to q=gate
    expect(input.value).toBe('gate ');
    // the next keystroke continues from "gate ", not "gate"
    fireEvent.change(input, { target: { value: 'gate 12' } });
    expect(input.value).toBe('gate 12');
  });

  it('still resyncs the box when q changes externally (Clear filters)', async () => {
    stubFetch({ vdl2_enabled: true });
    const { findByTestId, getByText } = renderPage();
    const input = (await findByTestId('vdl2-search')) as HTMLInputElement;
    fireEvent.change(input, { target: { value: 'gate' } });
    await new Promise((r) => setTimeout(r, 450));
    fireEvent.click(getByText(/clear/i));
    await waitFor(() => expect(input.value).toBe(''));
  });

  it('renders the message feed when enabled', async () => {
    stubFetch({
      vdl2_enabled: true,
      stats: { total: 5, last_hour: 2, aircraft: 3 },
      messages: [
        {
          id: 1,
          ts: 1_749_065_117,
          icao_hex: '48e95d',
          registration: 'SP-LYF',
          flight: 'LO6550',
          label: 'H1',
          freq: 136.725,
          dsta: 'EPWA',
          body: 'depart EPWA gate 12',
          decoder: 'vdlm2dec',
        },
      ],
    });
    const { findByText, getByTestId } = renderPage();
    expect(await findByText('depart EPWA gate 12')).toBeTruthy();
    await waitFor(() => expect(getByTestId('vdl2-stat-total').textContent).toContain('5'));
    expect(getByTestId('vdl2-row-hex').textContent).toBe('48e95d');
  });

  it('shows the disabled notice when the feature is off', async () => {
    stubFetch({ vdl2_enabled: false });
    const { findByTestId } = renderPage();
    expect(await findByTestId('vdl2-disabled')).toBeTruthy();
  });

  it('shows the unavailable notice when enabled but vdl2.db not reachable', async () => {
    stubFetch({ vdl2_enabled: true, available: false });
    const { findByTestId } = renderPage();
    expect(await findByTestId('vdl2-unavailable')).toBeTruthy();
  });

  it('shows an error state when settings fail to load', async () => {
    globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : ((input as Request).url ?? String(input));
      if (url.includes('/api/settings')) return new Response('boom', { status: 500 });
      return new Response(JSON.stringify({}), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    }) as unknown as typeof fetch;
    const { findByText } = renderPage();
    expect(await findByText(/Failed to load runtime settings/)).toBeTruthy();
  });

  it('shows the empty state when enabled with no messages', async () => {
    stubFetch({ vdl2_enabled: true, messages: [] });
    const { findByTestId } = renderPage();
    expect(await findByTestId('vdl2-empty')).toBeTruthy();
  });
});

describe('Vdl2 page partial-blocks toggle', () => {
  const messageUrls = () =>
    (globalThis.fetch as unknown as ReturnType<typeof vi.fn>).mock.calls
      .map((c) => String(c[0]))
      .filter((u) => u.includes('/api/vdl2/messages'));

  it('does not request fragments by default and shows no Clear', async () => {
    stubFetch({ vdl2_enabled: true, messages: [] });
    const { findByTestId, queryByTestId, getByTestId } = renderPage();
    await findByTestId('vdl2-empty');
    expect((getByTestId('vdl2-frag') as HTMLInputElement).checked).toBe(false);
    expect(messageUrls().every((u) => !u.includes('fragments'))).toBe(true);
    expect(queryByTestId('vdl2-clear')).toBeNull(); // default state: nothing to clear
  });

  it('sends fragments=true when toggled on and Clear turns it off', async () => {
    stubFetch({ vdl2_enabled: true, messages: [] });
    const { findByTestId, getByTestId } = renderPage();
    await findByTestId('vdl2-empty');
    fireEvent.click(getByTestId('vdl2-frag'));
    await waitFor(() => expect(messageUrls().some((u) => u.includes('fragments=true'))).toBe(true));
    expect((getByTestId('vdl2-frag') as HTMLInputElement).checked).toBe(true);
    // Toggled on is an active filter: Clear appears.
    expect(await findByTestId('vdl2-clear')).toBeTruthy();
    fireEvent.click(getByTestId('vdl2-frag'));
    await waitFor(() => expect((getByTestId('vdl2-frag') as HTMLInputElement).checked).toBe(false));
  });

  it('Clear resets the toggle together with other filters', async () => {
    stubFetch({ vdl2_enabled: true, messages: [] });
    const { findByTestId, getByTestId, queryByTestId } = renderPage();
    await findByTestId('vdl2-empty');
    fireEvent.click(getByTestId('vdl2-frag'));
    fireEvent.change(getByTestId('vdl2-reg'), { target: { value: 'SP-LYF' } });
    fireEvent.click(await findByTestId('vdl2-clear'));
    await waitFor(() => expect(queryByTestId('vdl2-clear')).toBeNull());
    expect((getByTestId('vdl2-frag') as HTMLInputElement).checked).toBe(false);
  });
});

describe('Vdl2StatsCard self-gating', () => {
  it('makes no /api/vdl2/stats call when disabled', () => {
    const fetchSpy = vi.fn(
      async () =>
        new Response(JSON.stringify({}), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
    );
    globalThis.fetch = fetchSpy as unknown as typeof fetch;
    render(
      <QueryClientProvider client={newClient()}>
        <TooltipProvider>
          <Vdl2StatsCard enabled={false} />
        </TooltipProvider>
      </QueryClientProvider>,
    );
    const calls = fetchSpy.mock.calls as unknown as unknown[][];
    const calledStats = calls.some((c) => String(c[0] ?? '').includes('vdl2/stats'));
    expect(calledStats).toBe(false);
  });
});

describe('Nav VDL2 capability', () => {
  function renderNav(enabled: boolean) {
    stubFetch({ vdl2_enabled: enabled });
    return render(
      <QueryClientProvider client={newClient()}>
        <TooltipProvider>
          <MemoryRouter initialEntries={['/']}>
            <Nav />
          </MemoryRouter>
        </TooltipProvider>
      </QueryClientProvider>,
    );
  }

  it('shows the VDL2 link when enabled', async () => {
    const { findByTestId } = renderNav(true);
    expect(await findByTestId('nav-desktop-vdl2')).toBeTruthy();
  });

  it('hides the VDL2 link when disabled', async () => {
    renderNav(false);
    // Settings resolves to disabled; the nav must never show a VDL2 item.
    await waitFor(() => {
      expect(document.querySelector('[data-testid="nav-desktop-settings"]')).toBeTruthy();
    });
    expect(document.querySelector('[data-testid="nav-desktop-vdl2"]')).toBeNull();
  });
});

describe('Vdl2 page pre-freeze fixes', () => {
  const fetchUrls = () =>
    (globalThis.fetch as unknown as ReturnType<typeof vi.fn>).mock.calls.map((c) => String(c[0]));

  // Like stubFetch, but lets a test force individual endpoints to fail.
  function stubFailing(fail: { health?: boolean; stats?: boolean }) {
    globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : ((input as Request).url ?? String(input));
      const json = (b: unknown) =>
        new Response(JSON.stringify(b), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      if (url.includes('/api/settings')) return json({ vdl2_enabled: true });
      if (url.includes('/api/health')) {
        return fail.health
          ? new Response('boom', { status: 500 })
          : json({ vdl2: { available: true } });
      }
      if (url.includes('/api/vdl2/stats')) {
        return fail.stats
          ? new Response('boom', { status: 500 })
          : json({ total: 1, last_hour: 1, aircraft: 1 });
      }
      if (url.includes('/api/vdl2/messages')) return json({ messages: [], next_before_id: null });
      return json({});
    }) as unknown as typeof fetch;
  }

  it('requests the narrow stats summary, not the full stats payload', async () => {
    stubFetch({ vdl2_enabled: true, stats: { total: 5, last_hour: 2, aircraft: 3 } });
    const { findByTestId } = renderPage();
    await findByTestId('vdl2-empty');
    const statsUrls = fetchUrls().filter((u) => u.includes('/api/vdl2/stats'));
    expect(statsUrls.length).toBeGreaterThan(0);
    expect(statsUrls.every((u) => u.includes('summary=true'))).toBe(true);
  });

  it('does not share its stats query key with the Stats-page card', async () => {
    // Same client: the page's summary result must not be served to the card
    // (which needs the full payload), nor vice versa.
    stubFetch({ vdl2_enabled: true, stats: { total: 5, last_hour: 2, aircraft: 3 } });
    const client = newClient();
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={['/vdl2']}>
          <TooltipProvider delayDuration={0}>
            <Vdl2Page />
          </TooltipProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    await waitFor(() => expect(fetchUrls().some((u) => u.includes('summary=true'))).toBe(true));
    const keys = client
      .getQueryCache()
      .getAll()
      .map((q) => JSON.stringify(q.queryKey));
    expect(keys).not.toContain(JSON.stringify(['vdl2-stats']));
  });

  it('hints that stats are unavailable when the stats query fails', async () => {
    stubFailing({ stats: true });
    const { findByTestId, getByTestId } = renderPage();
    expect((await findByTestId('vdl2-stats-error')).textContent).toMatch(/unavailable/i);
    expect(getByTestId('vdl2-stat-total').textContent).toContain('—');
  });

  it('shows no stats hint when stats load fine', async () => {
    stubFailing({});
    const { findByTestId, queryByTestId } = renderPage();
    await waitFor(async () =>
      expect((await findByTestId('vdl2-stat-total')).textContent).toContain('1'),
    );
    expect(queryByTestId('vdl2-stats-error')).toBeNull();
  });

  it('looks again by itself until VDL2 is reachable', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      let answer: 'fail' | 'slow' | 'down' | 'up' = 'fail';
      let release = () => {};
      const seen: string[] = [];
      globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        const json = (b: unknown, status = 200) => new Response(JSON.stringify(b), { status });
        if (url.includes('/api/settings')) return json({ vdl2_enabled: true });
        if (url.includes('/api/health')) {
          seen.push(answer);
          if (answer === 'slow')
            return new Promise<Response>((resolve) => {
              release = () => resolve(json({}, 500));
            });
          if (answer === 'fail') return json({}, 500);
          return json({ vdl2: { available: answer === 'up' } });
        }
        if (url.includes('/api/vdl2/messages')) return json({ messages: [], next_before_id: null });
        return json({ total: 1, last_hour: 1, aircraft: 1 });
      }) as unknown as typeof fetch;
      const { findByTestId, getByTestId } = renderPage();
      await findByTestId('vdl2-status-error');

      // While the second check runs, the page still says that the first failed.
      answer = 'slow';
      await act(() => vi.advanceTimersByTimeAsync(31_000));
      expect(seen).toEqual(['fail', 'slow']);
      expect(getByTestId('vdl2-status-error')).toBeTruthy();
      await act(async () => release());

      answer = 'down';
      await act(() => vi.advanceTimersByTimeAsync(31_000));
      expect(getByTestId('vdl2-unavailable')).toBeTruthy();
      answer = 'up';
      await act(() => vi.advanceTimersByTimeAsync(31_000));
      await findByTestId('vdl2-empty');

      // Reachable again: no more polling.
      const n = seen.length;
      await act(() => vi.advanceTimersByTimeAsync(120_000));
      expect(seen).toHaveLength(n);
    } finally {
      vi.useRealTimers();
    }
  });

  it('does not keep asking while the feature is switched off', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      stubFetch({ vdl2_enabled: false });
      const { findByTestId } = renderPage();
      await findByTestId('vdl2-disabled');
      const n = fetchUrls().filter((u) => u.includes('/api/health')).length;
      await act(() => vi.advanceTimersByTimeAsync(120_000));
      expect(fetchUrls().filter((u) => u.includes('/api/health'))).toHaveLength(n);
    } finally {
      vi.useRealTimers();
    }
  });

  it('says status could not be loaded (not "DB unreachable") when /api/health fails', async () => {
    stubFailing({ health: true });
    const { findByTestId, queryByTestId } = renderPage();
    const el = await findByTestId('vdl2-status-error');
    expect(el.textContent).toMatch(/status/i);
    expect(queryByTestId('vdl2-unavailable')).toBeNull();
  });

  describe('registration filter debounce', () => {
    const messageUrls = () => fetchUrls().filter((u) => u.includes('/api/vdl2/messages'));

    it('keeps the input responsive but queries once per pause', async () => {
      stubFetch({ vdl2_enabled: true, messages: [] });
      const { findByTestId, getByTestId } = renderPage();
      await findByTestId('vdl2-empty');
      const before = messageUrls().length;
      const input = getByTestId('vdl2-reg') as HTMLInputElement;
      fireEvent.change(input, { target: { value: 'S' } });
      fireEvent.change(input, { target: { value: 'SP' } });
      fireEvent.change(input, { target: { value: 'SP-' } });
      // Input reflects every keystroke immediately…
      expect(input.value).toBe('SP-');
      // …but no request fires for the intermediate values.
      expect(
        messageUrls()
          .slice(before)
          .some((u) => u.includes('reg=')),
      ).toBe(false);
      await waitFor(() => expect(messageUrls().some((u) => u.includes('reg=SP-'))).toBe(true), {
        timeout: 2000,
      });
      const regUrls = messageUrls().filter((u) => u.includes('reg='));
      expect(regUrls.every((u) => u.includes('reg=SP-'))).toBe(true);
    });
  });
});

describe('Vdl2 page availability gating (batch 3 F1)', () => {
  const vdl2Calls = () =>
    (globalThis.fetch as unknown as ReturnType<typeof vi.fn>).mock.calls
      .map((c) => String(c[0]))
      .filter((u) => u.includes('/api/vdl2/'));

  it('makes no /api/vdl2/* request when enabled but the DB is unavailable', async () => {
    stubFetch({ vdl2_enabled: true, available: false });
    const { findByTestId } = renderPage();
    await findByTestId('vdl2-unavailable');
    expect(vdl2Calls()).toEqual([]);
  });

  it('makes no /api/vdl2/* request while the health check is still loading', async () => {
    globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : ((input as Request).url ?? String(input));
      if (url.includes('/api/health')) return new Promise<Response>(() => {});
      return new Response(JSON.stringify({ vdl2_enabled: true }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    }) as unknown as typeof fetch;
    renderPage();
    const urls = () =>
      (globalThis.fetch as unknown as ReturnType<typeof vi.fn>).mock.calls.map((c) => String(c[0]));
    // Settings resolved (enabled) and health requested but never answers.
    await waitFor(() => {
      expect(urls().some((u) => u.includes('/api/settings'))).toBe(true);
      expect(urls().some((u) => u.includes('/api/health'))).toBe(true);
    });
    await new Promise((r) => setTimeout(r, 100));
    expect(vdl2Calls()).toEqual([]);
  });
});

describe('Vdl2 page Clear button with frag filter (batch 3 F5)', () => {
  it('shows Clear when only the partial-blocks toggle is on', async () => {
    stubFetch({ vdl2_enabled: true, messages: [] });
    const { findByTestId, getByTestId, queryByTestId } = renderPage();
    await findByTestId('vdl2-empty');
    expect(queryByTestId('vdl2-clear')).toBeNull();
    fireEvent.click(getByTestId('vdl2-frag'));
    fireEvent.click(await findByTestId('vdl2-clear'));
    await waitFor(() => expect((getByTestId('vdl2-frag') as HTMLInputElement).checked).toBe(false));
    expect(queryByTestId('vdl2-clear')).toBeNull();
  });
});
