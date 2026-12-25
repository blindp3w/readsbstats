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
  globalThis.fetch = vi.fn(
    async () =>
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

  // A2612-45: TZ is pinned to UTC by test/setup.ts, so local midnight == UTC midnight.
  it('maps date_from to local midnight and date_to to the NEXT local midnight (half-open)', async () => {
    renderHistory('/history?date_from=2026-01-15&date_to=2026-01-15');
    await waitFor(() => {
      expect(flightsUrls().length).toBeGreaterThan(0);
    });
    const params = new URLSearchParams(flightsUrls().at(-1)!.split('?')[1]);
    expect(Number(params.get('from'))).toBe(Date.UTC(2026, 0, 15) / 1000);
    expect(Number(params.get('to'))).toBe(Date.UTC(2026, 0, 16) / 1000);
  });

  it('rolls date_to over a month boundary', async () => {
    renderHistory('/history?date_to=2026-01-31');
    await waitFor(() => {
      expect(flightsUrls().length).toBeGreaterThan(0);
    });
    const params = new URLSearchParams(flightsUrls().at(-1)!.split('?')[1]);
    expect(Number(params.get('to'))).toBe(Date.UTC(2026, 1, 1) / 1000);
  });
});

describe('History query params (A2612-45)', () => {
  const F = {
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
  function stubWithFlight() {
    globalThis.fetch = vi.fn(
      async () =>
        new Response(JSON.stringify({ total: 500, limit: 100, offset: 0, flights: [F] }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
    ) as unknown as typeof fetch;
  }
  const lastParams = () => new URLSearchParams(flightsUrls().at(-1)!.split('?')[1]);

  it('defaults to sort_by=first_seen, sort_dir=desc, limit=100, offset=0', async () => {
    renderHistory('/history');
    await waitFor(() => expect(flightsUrls().length).toBeGreaterThan(0));
    const p = lastParams();
    expect(p.get('sort_by')).toBe('first_seen');
    expect(p.get('sort_dir')).toBe('desc');
    expect(p.get('limit')).toBe('100');
    expect(p.get('offset')).toBe('0');
  });

  it('forwards ?sort_dir=asc and ?offset=200 to the request', async () => {
    renderHistory('/history?sort_dir=asc&offset=200');
    await waitFor(() => expect(flightsUrls().length).toBeGreaterThan(0));
    const p = lastParams();
    expect(p.get('sort_dir')).toBe('asc');
    expect(p.get('offset')).toBe('200');
  });

  it('treats an unknown sort_dir as desc', async () => {
    renderHistory('/history?sort_dir=sideways');
    await waitFor(() => expect(flightsUrls().length).toBeGreaterThan(0));
    expect(lastParams().get('sort_dir')).toBe('desc');
  });

  it('changing the sort drops offset from the URL and re-queries from page 1', async () => {
    stubWithFlight();
    const { getByTestId, findByTestId } = renderHistory('/history?offset=200');
    fireEvent.click(await findByTestId('flights-sort-max_alt_baro'));
    await waitFor(() => {
      expect(getByTestId('probe-params').textContent).not.toContain('offset');
    });
    expect(getByTestId('probe-params').textContent).toContain('sort_by=max_alt_baro');
    expect(getByTestId('probe-params').textContent).toContain('sort_dir=desc');
    await waitFor(() => {
      const p = lastParams();
      expect(p.get('sort_by')).toBe('max_alt_baro');
      expect(p.get('offset')).toBe('0');
    });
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
        new Response(JSON.stringify({ total: 0, limit: 100, offset: 0, flights: [] }), {
          status: 200,
        }),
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

describe('History exact epoch window from/to (A2611-47)', () => {
  const WIN = '/history?squawk=7700&from=1700000000&to=1700604800';

  async function lastParams() {
    await waitFor(() => {
      expect(flightsUrls().length).toBeGreaterThan(0);
    });
    return new URLSearchParams(flightsUrls().at(-1)!.split('?')[1]);
  }

  it('sends the URL from/to epochs to the API unchanged', async () => {
    renderHistory(WIN);
    const params = await lastParams();
    expect(params.get('from')).toBe('1700000000');
    expect(params.get('to')).toBe('1700604800');
    expect(params.get('squawk')).toBe('7700');
  });

  it('epoch from/to take priority over date_from/date_to', async () => {
    renderHistory(`${WIN}&date_from=2026-01-15&date_to=2026-01-16`);
    const params = await lastParams();
    expect(params.get('from')).toBe('1700000000');
    expect(params.get('to')).toBe('1700604800');
  });

  it.each([
    ['blank', '/history?from=&to='],
    ['inverted', '/history?from=1700604800&to=1700000000'],
    ['equal', '/history?from=1700000000&to=1700000000'],
    ['non-numeric', '/history?from=abc&to=def'],
    ['only from', '/history?from=1700000000'],
  ])('ignores %s from/to', async (_name, route) => {
    renderHistory(route);
    const params = await lastParams();
    expect(params.has('from')).toBe(false);
    expect(params.has('to')).toBe(false);
  });

  it('falls back to date_from when from/to are invalid', async () => {
    renderHistory('/history?from=1700604800&to=1700000000&date_from=2026-01-15');
    const params = await lastParams();
    expect(Number(params.get('from'))).toBeGreaterThan(1_700_000_000);
    expect(params.has('to')).toBe(false);
  });

  // A2611-R05: Number.isInteger(1e30) is true, but String(1e30) is "1e+30" which
  // the backend (`from: int`) rejects with 422 — and fmtTs(1e30) is "Invalid Date".
  it.each([
    ['fractional', '/history?from=1.5&to=3'],
    ['exponent', '/history?from=1e30&to=1e31'],
    ['hex', '/history?from=0x10&to=0x20'],
  ])('ignores a %s from/to (no API params, no Invalid Date)', async (_name, route) => {
    const { queryByTestId, container } = renderHistory(route);
    const params = await lastParams();
    expect(params.has('from')).toBe(false);
    expect(params.has('to')).toBe(false);
    expect(queryByTestId('history-chip-date')).toBeNull();
    expect(container.textContent).not.toContain('Invalid Date');
  });

  it('shows a Date chip for a valid window and none for an invalid one', () => {
    const { getByTestId, unmount } = renderHistory(WIN);
    expect(getByTestId('history-chip-date')).toBeTruthy();
    unmount();
    const r = renderHistory('/history?from=1700604800&to=1700000000');
    expect(r.queryByTestId('history-chip-date')).toBeNull();
  });

  it('removing the Date chip clears from/to (and offset) atomically', async () => {
    const { getByTestId } = renderHistory(`${WIN}&offset=200`);
    fireEvent.click(getByTestId('history-chip-date-remove'));
    await waitFor(() => {
      expect(getByTestId('probe-params').textContent).toBe('squawk=7700');
    });
  });

  it('Clear all removes from/to', async () => {
    const { getByTestId } = renderHistory(WIN);
    fireEvent.click(getByTestId('history-reset'));
    await waitFor(() => {
      expect(getByTestId('probe-params').textContent).toBe('');
    });
  });

  // Pick day "20" of the month shown in the open DatePicker popover.
  function pickDay20() {
    const popover = screen.getByTestId('date-picker-popover');
    const day = within(popover)
      .getAllByRole('button')
      .find((b) => b.textContent?.trim() === '20');
    expect(day).toBeDefined();
    fireEvent.click(day!);
  }

  it('editing a date filter clears from/to', async () => {
    const { getByTestId } = renderHistory(`${WIN}&date_from=2026-05-15`);
    await openAdvanced(getByTestId);
    fireEvent.click(getByTestId('history-filter-date-from'));
    pickDay20();
    await waitFor(() => {
      const p = getByTestId('probe-params').textContent ?? '';
      expect(p).toContain('date_from=2026-05-20');
      expect(p).not.toMatch(/(^|&)from=/);
      expect(p).not.toMatch(/(^|&)to=/);
    });
  });

  // A2611-R07: the Advanced DatePickers must reset pagination like every other
  // filter, and REPLACE (not push) the history entry.
  it.each([
    ['From', 'history-filter-date-from', 'date_from'],
    ['To', 'history-filter-date-to', 'date_to'],
  ])('picking the %s date drops offset and keeps REPLACE navigation', async (_n, testId, param) => {
    const { getByTestId } = renderHistory('/history?offset=50');
    await openAdvanced(getByTestId);
    expect(getByTestId('probe-params').textContent).toContain('offset=50');
    fireEvent.click(getByTestId(testId));
    pickDay20();
    await waitFor(() => {
      expect(getByTestId('probe-params').textContent).toMatch(
        new RegExp(`${param}=\\d{4}-\\d{2}-20`),
      );
    });
    expect(getByTestId('probe-params').textContent).not.toContain('offset');
    expect(getByTestId('probe-nav').textContent).toBe('REPLACE');
  });

  it('adding a date through the + filter picker clears stale from/to', async () => {
    // Inverted window -> ignored, so no Date chip and the picker offers Date.
    const { getByTestId } = renderHistory('/history?from=1700604800&to=1700000000');
    fireEvent.click(getByTestId('history-add-filter-trigger'));
    fireEvent.click(await waitFor(() => getByTestId('history-add-filter-field-date')));
    const content = await waitFor(() => getByTestId('history-add-filter-content'));
    fireEvent.click(within(content).getByLabelText('From date'));
    pickDay20();
    fireEvent.click(within(getByTestId('history-add-filter-content')).getByText('Add'));
    await waitFor(() => {
      const p = getByTestId('probe-params').textContent ?? '';
      expect(p).toMatch(/date_from=\d{4}-\d{2}-20/);
      expect(p).not.toMatch(/(^|&)from=/);
      expect(p).not.toMatch(/(^|&)to=/);
    });
  });
});
