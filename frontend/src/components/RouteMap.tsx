import { useEffect, useMemo, useRef, useState } from 'react';
import {
  Map,
  Source,
  Layer,
  Marker,
  AttributionControl,
  NavigationControl,
  type MapRef,
} from 'react-map-gl/maplibre';
import 'maplibre-gl/dist/maplibre-gl.css';
import '@/lib/maplibreWorker';
import { useBasemapStyle } from '@/hooks/useBasemapStyle';
import { routeFitKey } from '@/lib/routeFitKey';
import { Vdl2PointPopup } from '@/components/map/Vdl2PointPopup';
import { vdl2SourceLabel } from '@/lib/vdl2Points';
import type { Vdl2Position } from '@/lib/types';
import {
  buildRouteSegments,
  routeBounds,
  routePoints,
  ROUTE_ADSB_COLOR,
  type RoutePosition,
} from '@/lib/routeSegments';

// Flight route map. Each position becomes a vertex of a polyline; ADS-B vs
// MLAT segments are colored differently so users can spot multilateration
// gaps. Receiver location shown as a fixed marker. The pure position→GeoJSON
// transforms live in lib/routeSegments (unit-tested there).
//
// This module is lazy-loaded by Flight.tsx so other pages don't pull in
// MapLibre (~200 KB gz).
//
// PR #1 of the MapLibre migration (v2.4). Stack:
//   - maplibre-gl 6 + react-map-gl/maplibre 8
//   - CartoDB Dark Matter raster tiles (native dark, no CSS filter chain)
//   - GeoJSON line layer with data-driven color per segment

type Position = RoutePosition;

interface Props {
  positions: Position[];
  receiverLat: number | null;
  receiverLon: number | null;
  // Optional ACARS-derived fixes for this flight (VDL2 opt-in). Drawn as diamond markers
  // distinct from the ADS-B track, with a click popup and a legend entry. Absent/empty ⇒
  // the map renders exactly as before.
  acarsFixes?: Vdl2Position[];
}

const RECEIVER_COLOR = '#5b9af9';
// Route start matches the ADS-B track colour so the start marker
// visually 'belongs' to the dominant line colour. Aliased (not a fresh
// literal) so a future ADS-B colour tweak propagates here automatically.
const START_COLOR = ROUTE_ADSB_COLOR;
const END_COLOR = '#ef4444'; // danger red — "terminate"
// ACARS fixes: orange diamonds (theme token) — shape + hue differ from the round
// green/yellow/blue ADS-B track and start/end dots.
const ACARS_FIX_COLOR = 'var(--color-orange)';

export default function RouteMap({ positions, receiverLat, receiverLon, acarsFixes }: Props) {
  const mapRef = useRef<MapRef | null>(null);
  const basemapStyle = useBasemapStyle();

  // Per-segment coloured GeoJSON + the flat [lng, lat] point list. Both are
  // pure transforms in lib/routeSegments (coordinate-swap + segmentation live
  // there, unit-tested); memoised here only to keep referential stability for
  // the fitBounds effect and the <Source> data prop.
  const segmentsGeoJSON = useMemo(() => buildRouteSegments(positions), [positions]);
  const allPoints = useMemo(() => routePoints(positions), [positions]);
  const fixes = (acarsFixes ?? []).filter((f) => f.lat != null && f.lon != null);
  const [selectedFix, setSelectedFix] = useState<Vdl2Position | null>(null);

  // fitBounds replaces today's react-leaflet `FitBounds` useEffect. Runs
  // whenever the track changes shape; a key derived from length + endpoints
  // skips redundant fits on prop identity churn.
  //
  // Gated on the map's `load`: react-map-gl creates the MapLibre instance
  // asynchronously, so on the first pass mapRef is still null. Caching the key
  // before an actual fit (the old behaviour) skipped the fit for good and left
  // the map centred on the first point at zoom 9.
  const [mapReady, setMapReady] = useState(false);
  const lastFitKey = useRef<string | null>(null);
  useEffect(() => {
    const map = mapRef.current;
    if (!mapReady || !map || allPoints.length === 0) return;
    // Key on count + both coordinates of the endpoints (see lib/routeFitKey) —
    // longitude alone collided on tracks sharing endpoint longitudes (BUG-2).
    const key = routeFitKey(allPoints);
    if (key === lastFitKey.current) return;
    lastFitKey.current = key;
    map.fitBounds(routeBounds(allPoints), { padding: 20, duration: 0 });
  }, [allPoints, mapReady]);

  if (allPoints.length === 0 && receiverLat == null) {
    return (
      <div className="flex h-full items-center justify-center text-sm text-[var(--color-text-dim)]">
        no positions to plot
      </div>
    );
  }

  const initialCenter: [number, number] =
    allPoints[0] ??
    (receiverLat != null && receiverLon != null ? [receiverLon, receiverLat] : [0, 0]);

  // Hold the map back until the basemap tile URLs resolve (see useBasemapStyle).
  if (!basemapStyle) {
    return <div className="h-full w-full bg-[#0b0b0d]" />;
  }

  return (
    <Map
      ref={mapRef}
      mapStyle={basemapStyle}
      initialViewState={{ longitude: initialCenter[0], latitude: initialCenter[1], zoom: 9 }}
      onLoad={() => setMapReady(true)}
      scrollZoom={false}
      attributionControl={false}
      style={{ width: '100%', height: '100%', borderRadius: '0.25rem' }}
    >
      <AttributionControl compact position="bottom-right" />
      {fixes.length > 0 && (
        <div
          data-testid="route-acars-legend"
          className="pointer-events-none absolute bottom-2 left-2 z-[2] inline-flex items-center gap-1.5 rounded border border-[var(--color-border-default)] bg-[var(--color-surface)]/90 px-2 py-1 text-[11px] text-[var(--color-text-dim)] backdrop-blur"
        >
          <span
            aria-hidden="true"
            className="inline-block h-2 w-2 rotate-45 border border-white"
            style={{ backgroundColor: ACARS_FIX_COLOR }}
          />
          ACARS position
        </div>
      )}
      {/* Zoom + / − in top-right. Compass hidden — bearing rotation
          isn't relevant for a 2D flight route. */}
      <NavigationControl position="top-right" showCompass={false} />
      {segmentsGeoJSON.features.length > 0 && (
        <Source id="route" type="geojson" data={segmentsGeoJSON}>
          <Layer
            id="route-line"
            type="line"
            paint={{
              'line-color': ['get', 'color'],
              'line-width': 2,
              'line-opacity': 0.85,
            }}
            layout={{ 'line-cap': 'round', 'line-join': 'round' }}
          />
        </Source>
      )}

      {receiverLat != null && receiverLon != null && (
        <Marker longitude={receiverLon} latitude={receiverLat} anchor="center">
          <div
            role="img"
            aria-label="Receiver"
            title="Receiver"
            style={{
              width: 12,
              height: 12,
              borderRadius: '50%',
              backgroundColor: RECEIVER_COLOR,
              border: '2px solid #fff',
              boxSizing: 'border-box',
            }}
          />
        </Marker>
      )}

      {/* Start marker — green circle at the FIRST plotted position.
          Same circular shape as the receiver dot; color (green =
          ADS-B-track convention) distinguishes role. */}
      {allPoints.length >= 1 && (
        <Marker longitude={allPoints[0][0]} latitude={allPoints[0][1]} anchor="center">
          <div
            role="img"
            aria-label="Route start"
            title="Route start"
            data-testid="route-marker-start"
            style={{
              width: 12,
              height: 12,
              borderRadius: '50%',
              backgroundColor: START_COLOR,
              border: '2px solid #fff',
              boxSizing: 'border-box',
            }}
          />
        </Marker>
      )}

      {/* ACARS fixes — orange diamonds; click for source / time / altitude. A coarse
          (XID link) fix is hollow, mirroring the live-map overlay. */}
      {fixes.map((f, i) => (
        <Marker
          key={`${f.ts}-${f.lat}-${f.lon}-${i}`}
          longitude={f.lon}
          latitude={f.lat}
          anchor="center"
          onClick={(e) => {
            e.originalEvent.stopPropagation();
            setSelectedFix(f);
          }}
          style={{ cursor: 'pointer' }}
        >
          <button
            type="button"
            data-testid="route-acars-fix"
            aria-label={`ACARS position: ${vdl2SourceLabel(f)}`}
            className="block h-3 w-3 rotate-45 border-2 border-white p-0"
            style={{
              backgroundColor: f.precise === false ? 'transparent' : ACARS_FIX_COLOR,
              borderColor: f.precise === false ? ACARS_FIX_COLOR : '#fff',
              boxSizing: 'border-box',
            }}
          />
        </Marker>
      ))}
      {selectedFix && fixes.includes(selectedFix) && (
        <Vdl2PointPopup point={selectedFix} onClose={() => setSelectedFix(null)} offset={12} />
      )}

      {/* End marker — red circle at the LAST plotted position. */}
      {allPoints.length >= 2 && (
        <Marker
          longitude={allPoints[allPoints.length - 1][0]}
          latitude={allPoints[allPoints.length - 1][1]}
          anchor="center"
        >
          <div
            role="img"
            aria-label="Route end"
            title="Route end"
            data-testid="route-marker-end"
            style={{
              width: 12,
              height: 12,
              borderRadius: '50%',
              backgroundColor: END_COLOR,
              border: '2px solid #fff',
              boxSizing: 'border-box',
            }}
          />
        </Marker>
      )}
    </Map>
  );
}
