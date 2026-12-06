// LiveMap coordinate order: the API speaks Leaflet [lat, lon]; MapLibre / GeoJSON want
// [lng, lat]. The swap happens in four places (first-fit jumpTo, heatmap, coverage
// polygon, selected-aircraft trail). Asymmetric lat/lon values make a missing or
// doubled swap visible.
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, act } from '@testing-library/react';
import type { ReactNode } from 'react';

vi.unmock('@/components/LiveMap');

let mapProps: Record<string, any> = {};
const sources: Record<string, any> = {};
const jumpTo = vi.fn();

vi.mock('@/lib/maplibreWorker', () => ({}));
vi.mock('@/hooks/useBasemapStyle', () => ({
  useBasemapStyle: () => ({ version: 8, sources: {}, layers: [] }),
}));
vi.mock('react-map-gl/maplibre', async () => {
  const React = await import('react');
  const Map = React.forwardRef<unknown, { children?: ReactNode } & Record<string, any>>(
    function FakeMap(props, ref) {
      mapProps = props;
      React.useImperativeHandle(ref, () => ({ jumpTo, getMap: () => null }), []);
      return <div data-testid="fake-map">{props.children}</div>;
    },
  );
  return {
    Map,
    Source: ({ id, data, children }: { id: string; data: unknown; children?: ReactNode }) => {
      sources[id] = data;
      return <>{children}</>;
    },
    Layer: () => null,
    Marker: ({ children }: { children?: ReactNode }) => <div>{children}</div>,
    Popup: ({ children }: { children?: ReactNode }) => <div>{children}</div>,
    AttributionControl: () => null,
    NavigationControl: () => null,
  };
});

const { default: LiveMap } = await import('@/components/LiveMap');

const mkAircraft = (trail: [number, number, number][]) => ({
  flight_id: 7,
  icao_hex: 'abc123',
  callsign: 'TST1',
  registration: null,
  aircraft_type: null,
  category: null,
  primary_source: null,
  flags: 0,
  origin_icao: null,
  dest_icao: null,
  lat: 52,
  lon: 21,
  ts: 1,
  alt_baro: null,
  gs: null,
  track: 0,
  source_type: null,
  seconds_ago: 1,
  trail,
});

describe('LiveMap [lat, lon] -> [lng, lat] boundary', () => {
  beforeEach(() => {
    jumpTo.mockReset();
    for (const k of Object.keys(sources)) delete sources[k];
  });

  const renderMap = (extra: Record<string, unknown> = {}) =>
    render(
      <LiveMap
        aircraft={[
          mkAircraft([
            [50.1, 20.1, 1],
            [50.2, 20.2, 2],
            [50.3, 20.3, 3],
          ]),
        ]}
        receiverLat={52}
        receiverLon={21}
        selectedFlightId={null}
        onSelect={() => {}}
        initialCenter={null}
        {...extra}
      />,
    );

  it('first fit jumps to [lon, lat] at zoom 8', () => {
    renderMap({ initialCenter: [52, 21] });
    expect(jumpTo).not.toHaveBeenCalled(); // gated on map load
    act(() => mapProps.onLoad());
    expect(jumpTo).toHaveBeenCalledTimes(1);
    expect(jumpTo).toHaveBeenCalledWith({ center: [21, 52], zoom: 8 });
  });

  it('heatmap points become GeoJSON Points at [lon, lat] carrying the weight', () => {
    renderMap({ heatmapPoints: [[52.1, 21.2, 3]] });
    const fc = sources.heatmap;
    expect(fc.features).toHaveLength(1);
    expect(fc.features[0].geometry).toEqual({ type: 'Point', coordinates: [21.2, 52.1] });
    expect(fc.features[0].properties).toEqual({ weight: 3 });
  });

  it('coverage polygon ring is swapped to [lon, lat] and closed', () => {
    renderMap({
      coveragePolygon: [
        [52, 21],
        [53, 22],
        [52, 23],
      ],
    });
    const f = sources.coverage;
    expect(f.geometry.type).toBe('Polygon');
    expect(f.geometry.coordinates[0]).toEqual([
      [21, 52],
      [22, 53],
      [23, 52],
      [21, 52],
    ]);
  });

  it('selected aircraft trail LineString is swapped to [lon, lat]', () => {
    renderMap({ selectedFlightId: 7 });
    expect(sources.trail.geometry).toEqual({
      type: 'LineString',
      coordinates: [
        [20.1, 50.1],
        [20.2, 50.2],
        [20.3, 50.3],
      ],
    });
  });

  it('no trail is drawn when nothing (or another flight) is selected', () => {
    const { unmount } = renderMap({ selectedFlightId: null });
    expect(sources.trail).toBeUndefined();
    unmount();
    renderMap({ selectedFlightId: 99 });
    expect(sources.trail).toBeUndefined();
  });
});
