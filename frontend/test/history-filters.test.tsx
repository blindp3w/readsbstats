/**
 * History page filter dropdowns — Source and Flag are Radix Selects with
 * a sentinel "any" value (Radix Select.Item forbids empty-string values).
 *
 * Verifies the trigger renders, the options appear on open, and the URL
 * search param updates correctly (incl. translating sentinel ↔ empty).
 */

import { describe, it, expect, beforeEach, vi } from 'vitest';
import { render, fireEvent, waitFor, screen, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, Routes, Route, useSearchParams, useNavigationType } from 'react-router-dom';
import { TooltipProvider } from '@/components/ui/Tooltip';
import History from '@/pages/History';

function setupFetchStub() {
  globalThis.fetch = vi.fn(async () =>
    new Response(JSON.stringify({ total: 0, limit: 100, offset: 0, flights: [] }), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    }),
  ) as unknown as typeof fetch;
}

// Collect every /api/flights URL the fetch stub saw, so we can assert on the
// query string the page built (the `from`/`to` epoch mapping).
function flightsUrls(): string[] {
  const fetchMock = globalThis.fetch as unknown as { mock: { calls: unknown[][] } };
  return fetchMock.mock.calls
    .map((c) => (typeof c[0] === 'string' ? c[0] : String(c[0])))
    .filter((u) => u.includes('/api/flights?'));
}

// Probe component to expose the current URL search params for assertion.
function SearchProbe() {
  const [params] = useSearchParams();
  return <span data-testid="probe-params">{params.toString()}</span>;
}

// Exposes the last navigation type (POP initially, then PUSH / REPLACE).
function NavProbe() {
  return <span data-testid="probe-nav">{useNavigationType()}</span>;
}

function renderHistory(initialRoute = '/history') {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <TooltipProvider>
        <MemoryRouter initialEntries={[initialRoute]}>
          <Routes>
            <Route
              path="/history"
              element={
                <>
                  <History />
                  <SearchProbe />
                  <NavProbe />
                </>
              }
            />
          </Routes>
        </MemoryRouter>
      </TooltipProvider>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  setupFetchStub();
  globalThis.localStorage.clear();
});

// M8.3 — the Source / Flag triggers now live inside the Advanced
// disclosure (collapsed by default). Helper opens it before each
// assertion so the existing form-level tests keep covering the
// dropdowns / sentinel translation as before.
async function openAdvanced(getByTestId: (id: string) => HTMLElement): Promise<void> {
  fireEvent.click(getByTestId('history-advanced-trigger'));
  await waitFor(() => {
    expect(document.querySelector('[data-testid="history-filter-source"]')).toBeTruthy();
  });
}

describe('History filter dropdowns', () => {
  it('Source trigger renders with default "any" label', async () => {
    const { getByTestId } = renderHistory();
    await openAdvanced(getByTestId);
    const trigger = getByTestId('history-filter-source');
    expect(trigger.textContent).toContain('any');
  });

  // Radix renders a visually-hidden native <select> with every option's text
  // even while closed, so asserting on document.body text proves nothing about
  // the dropdown. Assert on the opened listbox and its role="option" items.
  async function openListbox(trigger: HTMLElement) {
    expect(screen.queryByRole('listbox')).toBeNull(); // closed before the keypress
    trigger.focus();
    // Radix Select opens on Enter/Space via keyboard.
    fireEvent.keyDown(trigger, { key: 'Enter' });
    const listbox = await screen.findByRole('listbox');
    return within(listbox)
      .getAllByRole('option')
      .map((o) => o.textContent);
  }

  it('opening Source lists exactly any + the 4 sources in the listbox', async () => {
    const { getByTestId } = renderHistory();
    await openAdvanced(getByTestId);
    const options = await openListbox(getByTestId('history-filter-source'));
    expect(options).toEqual(['any', 'ADS-B', 'MLAT', 'mixed', 'other']);
  });

  it('opening Flag lists exactly any + the 3 flags in the listbox', async () => {
    const { getByTestId } = renderHistory();
    await openAdvanced(getByTestId);
    const options = await openListbox(getByTestId('history-filter-flags'));
    expect(options).toEqual(['any', 'military', 'interesting', 'anonymous']);
  });

  it('hydrates the trigger label from a pre-populated URL param', async () => {
    // With ?source=mlat present, the chip row renders a "Source: MLAT"
    // label *and* the Advanced trigger label hydrates from the URL.
    const { getByTestId } = renderHistory('/history?source=mlat');
    await openAdvanced(getByTestId);
    expect(getByTestId('history-filter-source').textContent).toContain('MLAT');
  });
});

describe('History date param epoch mapping (BUG-1)', () => {
  it('does NOT emit from=0 for a malformed ?date_from', async () => {
    // A malformed date_from (e.g. a shared/edited URL) must not map to epoch 0
    // — that silently filters "from 1970" and returns empty results.
    renderHistory('/history?date_from=foo');
    await waitFor(() => {
      expect(flightsUrls().length).toBeGreaterThan(0);
    });
    const url = flightsUrls().at(-1)!;
    const params = new URLSearchParams(url.split('?')[1]);
    expect(params.has('from')).toBe(false);
    expect(url).not.toContain('from=0');
  });

  it('still maps a valid ?date_from to a non-zero epoch', async () => {
    renderHistory('/history?date_from=2026-01-15');
    await waitFor(() => {
      expect(flightsUrls().length).toBeGreaterThan(0);
    });
    const url = flightsUrls().at(-1)!;
    const params = new URLSearchParams(url.split('?')[1]);
    expect(params.has('from')).toBe(true);
    expect(Number(params.get('from'))).toBeGreaterThan(0);
  });
});

describe('History has_acars param vs the VDL2 config flag', () => {
  // settings: object → resolves with it; 'pending' → never resolves (still loading).
  function stubSettings(settings: { vdl2_enabled: boolean } | 'pending') {
    globalThis.fetch = vi.fn((input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : String(input);
      if (url.includes('/api/settings')) {
        return settings === 'pending'
          ? new Promise<Response>(() => {})
          : Promise.resolve(new Response(JSON.stringify(settings), { status: 200 }));
      }
      if (url.includes('/api/health')) {
        return Promise.resolve(new Response(JSON.stringify({ vdl2: {} }), { status: 200 }));
      }
      return Promise.resolve(
        new Response(JSON.stringify({ total: 0, limit: 100, offset: 0, flights: [] }), { status: 200 }),
      );
    }) as unknown as typeof fetch;
  }
  const lastParams = () => new URLSearchParams(flightsUrls().at(-1)!.split('?')[1]);

  it('omits has_acars once settings say VDL2 is disabled', async () => {
    stubSettings({ vdl2_enabled: false });
    renderHistory('/history?has_acars=true');
    await waitFor(() => {
      expect(flightsUrls().length).toBeGreaterThan(0);
      expect(lastParams().has('has_acars')).toBe(false);
    });
  });

  it('still sends has_acars while settings are loading (no unfiltered flash)', async () => {
    stubSettings('pending');
    renderHistory('/history?has_acars=true');
    await waitFor(() => expect(flightsUrls().length).toBeGreaterThan(0));
    expect(flightsUrls().every((u) => u.includes('has_acars=true'))).toBe(true);
  });

  it('sends has_acars when VDL2 is enabled', async () => {
    stubSettings({ vdl2_enabled: true });
    renderHistory('/history?has_acars=true');
    await waitFor(() => expect(flightsUrls().length).toBeGreaterThan(0));
    await new Promise((r) => setTimeout(r, 50));
    expect(flightsUrls().every((u) => u.includes('has_acars=true'))).toBe(true);
  });
});

// A2611-06 — editing an Advanced-form filter must reset pagination (a stale
// `offset` leaves "N flights match" over an empty page), and must REPLACE the
// history entry (A13-010: one entry per keystroke floods the back button).
describe('History Advanced-form filters reset offset', () => {
  it('typing a callsign from ?offset=200 drops offset and keeps REPLACE navigation', async () => {
    const { getByTestId } = renderHistory('/history?offset=200');
    await openAdvanced(getByTestId);
    expect(getByTestId('probe-params').textContent).toContain('offset=200');
    fireEvent.change(getByTestId('history-filter-callsign'), { target: { value: 'LOT' } });
    await waitFor(() => {
      expect(getByTestId('probe-params').textContent).toContain('callsign=LOT');
    });
    expect(getByTestId('probe-params').textContent).not.toContain('offset');
    expect(getByTestId('probe-nav').textContent).toBe('REPLACE');
    // a second keystroke stays REPLACE (no history flood)
    fireEvent.change(getByTestId('history-filter-callsign'), { target: { value: 'LOT1' } });
    await waitFor(() => {
      expect(getByTestId('probe-params').textContent).toContain('callsign=LOT1');
    });
    expect(getByTestId('probe-nav').textContent).toBe('REPLACE');
  });

  it.each([
    ['history-filter-icao', 'icao', '3c4b17'],
    ['history-filter-registration', 'registration', 'SP-LRF'],
    ['history-filter-type', 'aircraft_type', 'B738'],
    ['history-filter-squawk', 'squawk', '7700'],
  ])('%s drops offset', async (testId, param, value) => {
    const { getByTestId } = renderHistory('/history?offset=200');
    await openAdvanced(getByTestId);
    fireEvent.change(getByTestId(testId), { target: { value } });
    await waitFor(() => {
      expect(getByTestId('probe-params').textContent).toContain(`${param}=`);
    });
    expect(getByTestId('probe-params').textContent).not.toContain('offset');
    expect(getByTestId('probe-nav').textContent).toBe('REPLACE');
  });

  it('clearing a filter back to empty also drops offset and the param', async () => {
    const { getByTestId } = renderHistory('/history?callsign=LOT&offset=200');
    await openAdvanced(getByTestId);
    fireEvent.change(getByTestId('history-filter-callsign'), { target: { value: '' } });
    await waitFor(() => {
      expect(getByTestId('probe-params').textContent).not.toContain('callsign');
    });
    expect(getByTestId('probe-params').textContent).not.toContain('offset');
  });

  it('selecting a Source drops offset; picking "any" clears the param', async () => {
    const { getByTestId, getByRole } = renderHistory('/history?source=mlat&offset=200');
    await openAdvanced(getByTestId);
    const trigger = getByTestId('history-filter-source');
    trigger.focus();
    fireEvent.keyDown(trigger, { key: 'Enter' });
    const listbox = await waitFor(() => getByRole('listbox'));
    const any = Array.from(listbox.querySelectorAll('[role="option"]')).find(
      (o) => o.textContent === 'any',
    )!;
    fireEvent.click(any);
    await waitFor(() => {
      expect(getByTestId('probe-params').textContent).not.toContain('source');
    });
    expect(getByTestId('probe-params').textContent).not.toContain('offset');
    expect(getByTestId('probe-nav').textContent).toBe('REPLACE');
  });
});
