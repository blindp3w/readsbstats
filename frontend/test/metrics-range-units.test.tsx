// A2611-46 — the "Max range" panel (metres from /api/metrics) must follow the
// user's units instead of a hard-coded "km".
import { describe, it, expect, beforeEach, vi } from 'vitest';
import { render, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, Routes, Route } from 'react-router-dom';
import { TooltipProvider } from '@/components/ui/Tooltip';
import { useUnitsStore } from '@/store/units';

const options: any[] = [];
vi.mock('@/components/charts/EChart', () => ({
  EChart: (props: any) => {
    options.push(props.option);
    return null;
  },
}));

import Metrics from '@/pages/Metrics';

const METRICS = {
  bucket_seconds: 60,
  metrics: ['max_distance_m'],
  data: [
    [1_700_000_000, 1_700_000_060],
    [444_480, 444_480], // 240 NM
  ],
};

beforeEach(() => {
  options.length = 0;
  globalThis.localStorage.clear();
  globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
    const path = String(input).split('?')[0];
    const body = path.endsWith('/api/metrics')
      ? METRICS
      : path.endsWith('/api/metrics/health')
        ? { overall: 'ok', as_of: 0, checks: [] }
        : { ok: true };
    return new Response(JSON.stringify(body), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });
  }) as unknown as typeof fetch;
});

async function rangeTooltip(units: 'metric' | 'imperial' | 'aeronautical') {
  useUnitsStore.setState({ units });
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  render(
    <QueryClientProvider client={qc}>
      <TooltipProvider>
        <MemoryRouter initialEntries={['/metrics']}>
          <Routes>
            <Route path="/metrics" element={<Metrics />} />
          </Routes>
        </MemoryRouter>
      </TooltipProvider>
    </QueryClientProvider>,
  );
  await waitFor(() => {
    expect(
      options.some((o) => o?.series?.[0]?.name === 'max_distance_m' && o.series[0].data.length),
    ).toBe(true);
  });
  const opt = options
    .filter((o) => o?.series?.[0]?.name === 'max_distance_m' && o.series[0].data.length)
    .at(-1);
  return {
    tip: opt.tooltip.valueFormatter(444_480) as string,
    tick: opt.yAxis.axisLabel.formatter(444_480) as string,
  };
}

describe('Metrics "Max range" panel follows the user units', () => {
  it('imperial shows mi', async () => {
    const r = await rangeTooltip('imperial');
    expect(r.tip).toBe('276.2 mi');
    expect(r.tick).toContain('mi');
  });
  it('aeronautical shows nm', async () => {
    const r = await rangeTooltip('aeronautical');
    expect(r.tip).toBe('240.0 nm');
  });
  it('metric still shows km', async () => {
    const r = await rangeTooltip('metric');
    expect(r.tip).toBe('444.5 km');
  });
});
