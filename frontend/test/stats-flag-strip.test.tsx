import { describe, it, expect } from 'vitest';
import { render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { FlagBadgeStrip, type FlagCounts } from '@/components/stats/FlagBadgeStrip';

const baseCounts: FlagCounts = {
  military: 12,
  interesting: 4,
  anonymous: 47,
  squawks: { '7700': 1, '7600': 0, '7500': 0 },
};

function renderStrip(
  counts: FlagCounts = baseCounts,
  window?: { from?: number; to?: number },
) {
  return render(
    <MemoryRouter>
      <FlagBadgeStrip counts={counts} window={window} />
    </MemoryRouter>,
  );
}

describe('FlagBadgeStrip', () => {
  it('renders the three flag pills with counts and any non-zero squawks', () => {
    // Sprint 1 #3: only non-zero squawks render. baseCounts has only 7700=1.
    renderStrip();
    expect(screen.getByTestId('flag-pill-military').textContent).toContain('12');
    expect(screen.getByTestId('flag-pill-interesting').textContent).toContain('4');
    expect(screen.getByTestId('flag-pill-anonymous').textContent).toContain('47');
    expect(screen.getByTestId('flag-pill-squawk-7700').textContent).toContain('1');
    // 7600 and 7500 are 0 — must NOT render.
    expect(screen.queryByTestId('flag-pill-squawk-7600')).not.toBeInTheDocument();
    expect(screen.queryByTestId('flag-pill-squawk-7500')).not.toBeInTheDocument();
  });

  it('squawk pills link to the right /history filter URL', () => {
    renderStrip();
    const pill = screen.getByTestId('flag-pill-squawk-7700');
    expect(pill.getAttribute('href')).toBe('/history?squawk=7700');
  });

  it('flag pills link to the right /history filter URL', () => {
    renderStrip();
    expect(screen.getByTestId('flag-pill-military').getAttribute('href')).toBe(
      '/history?flags=military',
    );
    expect(screen.getByTestId('flag-pill-anonymous').getAttribute('href')).toBe(
      '/history?flags=anonymous',
    );
  });

  it('exposes accessible aria-labels mentioning the count', () => {
    renderStrip();
    expect(screen.getByTestId('flag-pill-military').getAttribute('aria-label')).toMatch(
      /^Military 12\b/,
    );
    expect(screen.getByTestId('flag-pill-squawk-7700').getAttribute('aria-label')).toMatch(
      /^Sq 7700 · .* 1\b/,
    );
  });

  it('hides all squawk pills when every squawk count is zero', () => {
    // Sprint 1 #3: dashboards treat empty state as silence (Datadog
    // convention). All-zero squawks should leave the strip showing only
    // the three flag pills, with no "0 emergencies" placeholder.
    renderStrip({
      military: 0,
      interesting: 0,
      anonymous: 0,
      squawks: { '7700': 0, '7600': 0, '7500': 0 },
    });
    expect(screen.queryByTestId('flag-pill-squawk-7700')).not.toBeInTheDocument();
    expect(screen.queryByTestId('flag-pill-squawk-7600')).not.toBeInTheDocument();
    expect(screen.queryByTestId('flag-pill-squawk-7500')).not.toBeInTheDocument();
  });

  it('hides all squawk pills when the squawks object is empty/missing', () => {
    renderStrip({
      military: 0,
      interesting: 0,
      anonymous: 0,
      squawks: {},
    });
    expect(screen.queryByTestId('flag-pill-squawk-7700')).not.toBeInTheDocument();
    expect(screen.queryByTestId('flag-pill-squawk-7500')).not.toBeInTheDocument();
  });

  it('still renders Military / Interesting / Anonymous pills at count 0', () => {
    // The three flag types are "kinds of contacts" — 0 is informative
    // ("I've seen no military"), so they stay visible. Only emergency
    // squawks are hidden at 0.
    renderStrip({
      military: 0,
      interesting: 0,
      anonymous: 0,
      squawks: {},
    });
    expect(screen.getByTestId('flag-pill-military')).toBeInTheDocument();
    expect(screen.getByTestId('flag-pill-interesting')).toBeInTheDocument();
    expect(screen.getByTestId('flag-pill-anonymous')).toBeInTheDocument();
  });
});

// A2611-47: the counts are for the selected Stats window, so the pills must
// link to History with that exact window (half-open [from, to) on both sides).
describe('FlagBadgeStrip window links', () => {
  const allCounts: FlagCounts = {
    military: 1,
    interesting: 1,
    anonymous: 1,
    squawks: { '7700': 1, '7600': 1, '7500': 1 },
  };

  it('appends from/to to every pill after the existing param', () => {
    renderStrip(allCounts, { from: 1_700_000_000, to: 1_700_604_800 });
    const win = 'from=1700000000&to=1700604800';
    expect(screen.getByTestId('flag-pill-military').getAttribute('href')).toBe(
      `/history?flags=military&${win}`,
    );
    expect(screen.getByTestId('flag-pill-interesting').getAttribute('href')).toBe(
      `/history?flags=interesting&${win}`,
    );
    expect(screen.getByTestId('flag-pill-anonymous').getAttribute('href')).toBe(
      `/history?flags=anonymous&${win}`,
    );
    for (const code of ['7700', '7600', '7500']) {
      expect(screen.getByTestId(`flag-pill-squawk-${code}`).getAttribute('href')).toBe(
        `/history?squawk=${code}&${win}`,
      );
    }
  });

  it('leaves links unchanged when there is no window (all-time) or only one bound', () => {
    renderStrip(allCounts, {});
    expect(screen.getByTestId('flag-pill-military').getAttribute('href')).toBe(
      '/history?flags=military',
    );
    expect(screen.getByTestId('flag-pill-squawk-7700').getAttribute('href')).toBe(
      '/history?squawk=7700',
    );
  });

  it('leaves links unchanged when only one bound is set', () => {
    renderStrip(allCounts, { from: 1_700_000_000 });
    expect(screen.getByTestId('flag-pill-anonymous').getAttribute('href')).toBe(
      '/history?flags=anonymous',
    );
  });
});
