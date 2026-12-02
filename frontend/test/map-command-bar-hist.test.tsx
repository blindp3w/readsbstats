/**
 * A2611-22 — entering HIST must mount exactly ONE date picker (and so open
 * exactly one popover). The bar used to render `histChip` in both the
 * desktop row and the mobile panel; both were CSS-hidden variants of the same
 * element, so two default-open pickers fought over focus and the auto-open
 * was lost. The variant is now picked in JS from the bar's own `sm` breakpoint.
 */
import { describe, it, expect, afterEach } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import { TooltipProvider } from '@/components/ui/Tooltip';
import { MapCommandBar, BELOW_SM_QUERY } from '@/components/map/MapCommandBar';

const BELOW_SM = BELOW_SM_QUERY;
const realMatchMedia = window.matchMedia;

function stubMatchMedia(belowSm: boolean) {
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    writable: true,
    value: (query: string) => ({
      matches: belowSm && query === BELOW_SM,
      media: query,
      onchange: null,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
      dispatchEvent: () => false,
    }),
  });
}

afterEach(() => {
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    writable: true,
    value: realMatchMedia,
  });
});

function baseProps(overrides: Record<string, unknown> = {}) {
  const noop = () => {};
  return {
    mode: 'live' as const,
    onModeChange: noop,
    mapWindow: '24h' as const,
    onMapWindowChange: noop,
    showHeatmap: false,
    onToggleHeatmap: noop,
    showCoverage: false,
    onToggleCoverage: noop,
    sidebarOpen: false,
    onToggleSidebar: noop,
    snapshotAt: null,
    snapshotIsError: false,
    snapshotIsStale: false,
    aircraftCount: 0,
    scrubMin: 0,
    scrubMax: 100,
    scrubValue: 100,
    onScrubChange: noop,
    onSeek: noop,
    onJumpNow: noop,
    rewindLabel: '',
    playing: false,
    onPlayToggle: noop,
    speed: 1 as const,
    onSpeedChange: noop,
    histDateISO: '2026-06-05',
    histTimeHHMM: '12:00',
    onHistDateChange: noop,
    onHistTimeChange: noop,
    histMinSec: 0,
    histMaxSec: 4_102_444_800,
    ...overrides,
  };
}

const bar = (overrides: Record<string, unknown> = {}) => (
  <TooltipProvider delayDuration={0}>
    <MapCommandBar {...(baseProps(overrides) as React.ComponentProps<typeof MapCommandBar>)} />
  </TooltipProvider>
);

describe.each([
  ['desktop', false],
  ['mobile', true],
])('MapCommandBar HIST entry — %s', (_name, belowSm) => {
  it('live -> hist mounts exactly one date picker with exactly one open popover', async () => {
    stubMatchMedia(belowSm);
    const { rerender } = render(bar({ mode: 'live' }));
    expect(screen.queryAllByTestId('map-hist-date-picker')).toHaveLength(0);
    rerender(bar({ mode: 'hist' }));
    expect(screen.getAllByTestId('map-hist-date-picker')).toHaveLength(1);
    await waitFor(() => expect(screen.getAllByTestId('date-picker-popover')).toHaveLength(1));
  });

  it('mounting directly in hist also yields a single picker', () => {
    stubMatchMedia(belowSm);
    render(bar({ mode: 'hist' }));
    // Mobile: the panel is only expanded after a mode change, so a cold mount
    // in hist shows the chip on desktop only; never more than one.
    expect(screen.queryAllByTestId('map-hist-date-picker').length).toBeLessThanOrEqual(1);
    if (!belowSm) expect(screen.getAllByTestId('map-hist-date-picker')).toHaveLength(1);
  });
});

describe('BELOW_SM_QUERY', () => {
  it('is the exact negation of Tailwind sm: (min-width: 40rem), in rem', () => {
    // A `max-width: 39.99rem` approximation left a 0.16 px band where JS said
    // desktop but the sm: variants were still inactive (A2611-R12).
    expect(BELOW_SM_QUERY).toBe('not all and (min-width: 40rem)');
  });
});

describe('MapCommandBar auto-expand', () => {
  it('desktop: switching to hist does not expand the (CSS-hidden) mobile panel', () => {
    stubMatchMedia(false);
    const { rerender } = render(bar({ mode: 'live' }));
    rerender(bar({ mode: 'hist' }));
    expect(screen.queryByTestId('map-mobile-expanded')).toBeNull();
  });

  it('mobile: switching to hist auto-expands the panel', () => {
    stubMatchMedia(true);
    const { rerender } = render(bar({ mode: 'live' }));
    expect(screen.queryByTestId('map-mobile-expanded')).toBeNull();
    rerender(bar({ mode: 'hist' }));
    expect(screen.getByTestId('map-mobile-expanded')).toBeTruthy();
  });
});

