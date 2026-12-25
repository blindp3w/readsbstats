/**
 * A2612-68: the receiver pulse is a CSS animation on one marker. As a map layer
 * changed on every frame it made MapLibre redraw the whole map all the time.
 */
import { describe, it, expect, vi, afterEach } from 'vitest';
import { render } from '@testing-library/react';
import type { ReactNode } from 'react';

vi.unmock('@/components/LiveMap');

const layers: string[] = [];
const markers: Record<string, any>[] = [];

vi.mock('@/lib/maplibreWorker', () => ({}));
vi.mock('@/hooks/useBasemapStyle', () => ({
  useBasemapStyle: () => ({ version: 8, sources: {}, layers: [] }),
}));
vi.mock('react-map-gl/maplibre', () => ({
  Map: ({ children }: { children?: ReactNode }) => <div>{children}</div>,
  Source: ({ children }: { children?: ReactNode }) => <>{children}</>,
  Layer: ({ id }: { id: string }) => {
    layers.push(id);
    return null;
  },
  Marker: (props: Record<string, any>) => {
    markers.push(props);
    return <div data-testid="marker">{props.children}</div>;
  },
  Popup: () => null,
  AttributionControl: () => null,
  NavigationControl: () => null,
}));

const { default: LiveMap } = await import('@/components/LiveMap');

const AC = {
  flight_id: 7,
  icao_hex: 'abc123',
  callsign: null,
  registration: null,
  aircraft_type: null,
  category: null,
  primary_source: null,
  flags: 0,
  origin_icao: null,
  dest_icao: null,
  lat: 53,
  lon: 22,
  ts: 1,
  alt_baro: null,
  gs: null,
  track: 0,
  source_type: null,
  seconds_ago: 1,
  trail: [],
} as const;

function renderMap(receiver: [number, number] | null) {
  layers.length = 0;
  markers.length = 0;
  return render(
    <LiveMap
      aircraft={[{ ...AC, trail: [] }]}
      receiverLat={receiver?.[0] ?? null}
      receiverLon={receiver?.[1] ?? null}
      selectedFlightId={null}
      onSelect={() => {}}
      initialCenter={null}
    />,
  );
}

afterEach(() => vi.restoreAllMocks());

describe('LiveMap receiver pulse (A2612-68)', () => {
  it('runs without a frame loop or a pulse layer', () => {
    const raf = vi.spyOn(globalThis, 'requestAnimationFrame');
    renderMap([52, 21]);
    expect(raf).not.toHaveBeenCalled();
    expect(layers).toEqual(['receiver-ring', 'receiver-dot']);
  });

  it('is a marker at the receiver that takes no clicks, drawn before the aircraft', () => {
    const { container, getAllByTestId } = renderMap([52, 21]);
    expect(markers).toHaveLength(2);
    expect(markers[0]).toMatchObject({ longitude: 21, latitude: 52, anchor: 'center' });
    expect(markers[0].style.pointerEvents).toBe('none');
    const pulse = container.querySelector('.receiver-pulse')!;
    expect(getAllByTestId('marker')[0].contains(pulse)).toBe(true);
    expect(pulse.getAttribute('aria-hidden')).toBe('true');
    expect(markers[1]).toMatchObject({ longitude: 22, latitude: 53 });
  });

  it('is absent while the receiver location is unknown', () => {
    const { container } = renderMap(null);
    expect(container.querySelector('.receiver-pulse')).toBeNull();
    expect(markers).toHaveLength(1);
  });
});
