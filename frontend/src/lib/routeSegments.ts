// Pure transforms for the flight RouteMap, extracted so they're unit-testable
// (the map component itself is mocked to null in jsdom — see test/setup.ts).
//
// Coordinate-order swap: the backend returns positions as [lat, lon]; GeoJSON
// and MapLibre use [lng, lat]. The swap happens here, once, at this boundary.
//
// Known cosmetic limitation (audit 2026-06-15, A8): only a length-1 run at the
// very START of the track loses its own colour — a LineString needs ≥2
// vertices and a 1-vertex LineString is invalid GeoJSON, so that point just
// seeds the next run and is drawn in the next run's colour. An isolated
// differently-coloured fix in the MIDDLE of the track is NOT dropped: every
// colour change seeds the next run with the previous point, so it gets its own
// 2-vertex segment (previous point -> isolated fix) in its own colour (see
// test/route-segments.test.ts). If the leading case ever matters, render
// isolated fixes as a CircleLayer rather than forcing a degenerate LineString.

export interface RoutePosition {
  ts: number;
  lat: number | null;
  lon: number | null;
  source_type: string | null;
}

export const ROUTE_ADSB_COLOR = '#22c55e';
export const ROUTE_MLAT_COLOR = '#eab308';
export const ROUTE_MIXED_COLOR = '#5b9af9';

// ADS-B vs MLAT vs mixed/unknown — MLAT gaps render in amber so users can spot
// multilateration stretches. `startsWith('adsb')` covers the readsb taxonomy
// (adsb_icao, adsb_icao_nt, …); bare 'mlat' is amber; everything else is mixed.
export function colorForSource(src: string | null | undefined): string {
  if (!src) return ROUTE_MIXED_COLOR;
  if (src.startsWith('adsb')) return ROUTE_ADSB_COLOR;
  if (src === 'mlat') return ROUTE_MLAT_COLOR;
  return ROUTE_MIXED_COLOR;
}

// Split a position list into contiguous same-source segments, each a coloured
// LineString feature. A colour change bridges the gap by seeding the next
// segment with the previous segment's last point, so adjacent segments touch.
export function buildRouteSegments(positions: RoutePosition[]): GeoJSON.FeatureCollection {
  const features: GeoJSON.Feature[] = [];
  let curCoords: [number, number][] = [];
  let curColor: string | null = null;
  for (const p of positions) {
    if (p.lat == null || p.lon == null) continue;
    const color = colorForSource(p.source_type);
    if (curColor === null) curColor = color;
    if (color !== curColor) {
      if (curCoords.length >= 2) {
        features.push({
          type: 'Feature',
          properties: { color: curColor },
          geometry: { type: 'LineString', coordinates: curCoords },
        });
      }
      curCoords = [curCoords[curCoords.length - 1] ?? [p.lon, p.lat]];
      curColor = color;
    }
    curCoords.push([p.lon, p.lat]);
  }
  if (curColor && curCoords.length >= 2) {
    features.push({
      type: 'Feature',
      properties: { color: curColor },
      geometry: { type: 'LineString', coordinates: curCoords },
    });
  }
  return { type: 'FeatureCollection', features };
}

// Flat [lng, lat] list (lat/lon-null positions dropped) used for the initial
// view centre and the post-load fitBounds.
// [[minLng, minLat], [maxLng, maxLat]] of a non-empty [lng, lat] point list —
// the LngLatBoundsLike shape fitBounds accepts.
export function routeBounds(
  points: readonly [number, number][],
): [[number, number], [number, number]] {
  let [minLng, minLat] = points[0];
  let [maxLng, maxLat] = points[0];
  for (const [lng, lat] of points) {
    if (lng < minLng) minLng = lng;
    if (lng > maxLng) maxLng = lng;
    if (lat < minLat) minLat = lat;
    if (lat > maxLat) maxLat = lat;
  }
  return [
    [minLng, minLat],
    [maxLng, maxLat],
  ];
}

export function routePoints(positions: RoutePosition[]): [number, number][] {
  const out: [number, number][] = [];
  for (const p of positions) {
    if (p.lat == null || p.lon == null) continue;
    out.push([p.lon, p.lat]);
  }
  return out;
}
