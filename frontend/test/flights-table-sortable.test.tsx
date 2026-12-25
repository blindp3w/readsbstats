/**
 * A2612-07: FlightsTable `sortableKeys` — columns outside the list render as
 * plain headers (no button, no aria-sort); omitting the prop keeps every
 * keyed column sortable.
 */
import { describe, it, expect, vi } from 'vitest';
import { render } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { FlightsTable, type Flight } from '@/components/FlightsTable';
import { ALL_SORT_KEYS, isSortKey } from '@/components/flightsSort';

const F: Flight = {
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

function renderTable(props: { sortableKeys?: readonly (typeof ALL_SORT_KEYS)[number][] } = {}) {
  return render(
    <MemoryRouter>
      <FlightsTable
        flights={[F]}
        isLoading={false}
        error={null}
        sortBy="first_seen"
        sortDir="desc"
        onSortChange={vi.fn()}
        {...props}
      />
    </MemoryRouter>,
  );
}

describe('FlightsTable sortableKeys (A2612-07)', () => {
  it('defaults to every keyed column being sortable', () => {
    const { queryByTestId } = renderTable();
    for (const k of ALL_SORT_KEYS) {
      // origin_icao has no dedicated column (the Route column is unkeyed)
      if (k === 'origin_icao') continue;
      expect(queryByTestId(`flights-sort-${k}`), k).not.toBeNull();
    }
  });

  it('columns outside sortableKeys render as plain headers', () => {
    const { queryByTestId, getByText } = renderTable({
      sortableKeys: ['first_seen', 'primary_source'],
    });
    expect(queryByTestId('flights-sort-first_seen')).not.toBeNull();
    expect(queryByTestId('flights-sort-primary_source')).not.toBeNull();
    for (const k of ['icao_hex', 'registration', 'callsign', 'max_gs']) {
      expect(queryByTestId(`flights-sort-${k}`), k).toBeNull();
    }
    // plain header text, no aria-sort, no pointer cursor
    const th = getByText('Reg').closest('th')!;
    expect(th.querySelector('button')).toBeNull();
    expect(th.getAttribute('aria-sort')).toBeNull();
    expect(th.className).not.toContain('cursor-pointer');
  });

  it('aria-sort is on the header cell, where screen readers look for it', () => {
    const { getByTestId, container } = renderTable();
    const cell = (k: string) => getByTestId(`flights-sort-${k}`).closest('th')!;
    expect(cell('first_seen').getAttribute('aria-sort')).toBe('descending');
    expect(cell('callsign').getAttribute('aria-sort')).toBe('none');
    expect(container.querySelector('button[aria-sort]')).toBeNull();
  });
});

describe('flightsSort module (A2612-07)', () => {
  it('ALL_SORT_KEYS holds the 12 backend sort keys and isSortKey validates against it', () => {
    expect(ALL_SORT_KEYS).toHaveLength(12);
    expect(isSortKey('primary_source')).toBe(true);
    expect(isSortKey('nope')).toBe(false);
  });
});
