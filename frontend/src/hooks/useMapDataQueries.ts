import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { apiJson } from '@/lib/api';
import { clampHist } from '@/lib/mapTime';
import { type MapWindow } from '@/components/map/MapCommandBar';
import { type Mode } from '@/components/map/MapModeControl';
import { MAP_SNAPSHOT_KEY, PLAYBACK_TICK_MS } from '@/hooks/useMapPlaybackState';
import { useVdl2Available } from '@/hooks/useVdl2Enabled';
import type { Vdl2ActiveResponse, Vdl2PositionsResponse } from '@/lib/types';
import { VDL2_MAP_WINDOW_MIN } from '@/lib/vdl2Points';

export interface Aircraft {
  flight_id: number;
  icao_hex: string;
  callsign: string | null;
  registration: string | null;
  aircraft_type: string | null;
  category: string | null;
  primary_source: string | null;
  flags: number;
  origin_icao: string | null;
  dest_icao: string | null;
  lat: number | null;
  lon: number | null;
  ts: number;
  alt_baro: number | null;
  gs: number | null;
  track: number | null;
  source_type: string | null;
  seconds_ago: number;
  trail: [number, number, number][];
}

export interface SnapshotResp {
  at: number;
  is_live: boolean;
  receiver_lat: number | null;
  receiver_lon: number | null;
  aircraft: Aircraft[];
}

export interface HeatmapResp {
  points: [number, number, number][];
  window: string;
  count: number;
}

export interface CoverageResp {
  polygon: [number, number][];
  max_range_nm: number;
  window: string;
}

// Subset of the playback state the data queries depend on: the snapshot
// query key/fn is a function of mode/rewindOffsetSec/histAt, which is why this
// hook TAKES the playback state rather than owning it.
export interface MapDataPlayback {
  mode: Mode;
  rewindOffsetSec: number;
  histAt: number | null;
  // Raw HIST time + window (see useMapPlaybackState). Optional so callers that
  // only know `histAt` keep working.
  histAtRaw?: number | null;
  maxRewindSec?: number;
  playing: boolean;
  jump?: number;
  speed: number;
}

export interface MapDataQueries {
  // Request state only. What the map shows is `snapshotData`.
  snapshot: ReturnType<typeof useQuery<SnapshotResp>>;
  snapshotData: SnapshotResp | undefined;
  heatmapQ: ReturnType<typeof useQuery<HeatmapResp>>;
  coverageQ: ReturnType<typeof useQuery<CoverageResp>>;
  vdl2ActiveQ: ReturnType<typeof useQuery<Vdl2ActiveResponse>>;
  vdl2PositionsQ: ReturnType<typeof useQuery<Vdl2PositionsResponse>>;
  vdl2Available: boolean;
  // overlay + window toggle state
  showHeatmap: boolean;
  setShowHeatmap: (next: boolean | ((v: boolean) => boolean)) => void;
  showCoverage: boolean;
  setShowCoverage: (next: boolean | ((v: boolean) => boolean)) => void;
  showVdl2: boolean;
  setShowVdl2: (next: boolean | ((v: boolean) => boolean)) => void;
  mapWindow: MapWindow;
  setMapWindow: (next: MapWindow) => void;
  // derived
  aircraft: Aircraft[];
  acarsActive: Set<string> | undefined;
}

// Owns every map data query plus the overlay/window toggle state, extracted
// verbatim from pages/Map.tsx. Takes `playback` because the snapshot query
// key + queryFn derive from mode/rewindOffsetSec/histAt.
export function useMapDataQueries(playback: MapDataPlayback): MapDataQueries {
  const { mode, rewindOffsetSec, histAt, playing, jump = 0, speed } = playback;
  const histAtKey = playback.histAtRaw !== undefined ? playback.histAtRaw : histAt;
  const maxRewindSec = playback.maxRewindSec;

  // ── overlays ──────────────────────────────────────────────────────────
  const [showHeatmap, setShowHeatmap] = useState(false);
  const [showCoverage, setShowCoverage] = useState(false);
  const [showVdl2, setShowVdl2] = useState(false);
  // VDL2 overlay is offered only when the feature is on AND vdl2.db is queryable.
  const vdl2Available = useVdl2Available();
  // 24h is the safe default: fast, small result set, server-side cache TTL
  // 5 min. Larger windows (7d/30d/all) scan millions of positions and can
  // cost > 384 MB peak on a Pi 4 (heatmap memory).
  const [mapWindow, setMapWindow] = useState<MapWindow>('24h');

  // In HIST mode with no date picked, don't fire a snapshot fetch — `at == null`
  // would otherwise be interpreted as Live by the backend.
  const snapshotEnabled = mode !== 'hist' || histAt != null;

  // Audit-13 A13-033 + react-hooks/purity: previously `at` was computed in
  // a useMemo that read `Date.now()` during render. The non-determinism
  // (a) flagged the audit's "extra fetch per slider tick" concern because
  // each render produced a slightly-different query key, and (b) was
  // impure under react-hooks v7. The query key now uses the deterministic
  // inputs (mode + rewindOffsetSec + histAt) and `Date.now()` runs once
  // per actual fetch inside queryFn.
  const snapshot = useQuery<SnapshotResp>({
    // HIST keys on the raw time: the exposed histAt is re-clamped on every
    // nowSec tick at the oldest edge, which would refetch (and blank the map,
    // see snapshotData) every 10 s while parked (A2612-09).
    queryKey: [
      MAP_SNAPSHOT_KEY,
      mode,
      mode === 'rewind' ? rewindOffsetSec : null,
      histAtKey ?? null,
    ],
    queryFn: ({ signal }) => {
      const qs = new URLSearchParams({ trail: '20' });
      let at: number | null = null;
      if (mode === 'hist') {
        // Clamp with a fresh clock at fetch time so a refetch (focus, retry)
        // of a parked position never sends an `at` past the history limit.
        at =
          histAtKey != null && maxRewindSec != null
            ? clampHist(histAtKey, Math.floor(Date.now() / 1000), maxRewindSec)
            : histAt;
      } else if (mode === 'rewind') at = Math.floor(Date.now() / 1000) - rewindOffsetSec;
      if (at != null) qs.set('at', String(at));
      return apiJson<SnapshotResp>(`map/snapshot?${qs.toString()}`, { signal });
    },
    // Rewind at 1x keeps a constant offset (viewed time = now - offset), so
    // the key never changes and nothing would refetch: poll at the playback
    // tick so the viewed time advances. At >1x the offset (hence the key)
    // changes every tick, which already triggers a fetch — no timer there.
    refetchInterval:
      mode === 'live'
        ? 10_000
        : mode === 'rewind' && playing && speed === 1
          ? PLAYBACK_TICK_MS
          : false,
    refetchIntervalInBackground: false,
    staleTime: 5_000,
    enabled: snapshotEnabled,
  });

  // During playback every tick has its own query key. The last snapshot stays
  // until the next one arrives, and when a step fails; otherwise the map would
  // blink and an open aircraft panel would close (A2612-61). After a jump by hand
  // the previous moment is cleared at once: markers from two moments would look
  // like one aircraft in two places. Not placeholderData: that shows nothing for
  // a failed request, and does not know which jump the old data belongs to.
  const [held, setHeld] = useState<{ jump: number; data: SnapshotResp } | null>(null);
  if (snapshot.data && (held?.data !== snapshot.data || held.jump !== jump)) {
    setHeld({ jump, data: snapshot.data });
  }
  const snapshotData = snapshot.data ?? (held?.jump === jump ? held.data : undefined);

  // Overlay data — only fetched when toggled on. Window changes invalidate
  // the queryKey; switching off unmounts the query.
  const heatmapQ = useQuery<HeatmapResp>({
    queryKey: ['map-heatmap', mapWindow],
    queryFn: () => apiJson<HeatmapResp>(`map/heatmap?window=${mapWindow}`),
    enabled: showHeatmap,
    staleTime: 60_000,
  });

  const coverageQ = useQuery<CoverageResp>({
    queryKey: ['map-coverage', mapWindow],
    queryFn: () => apiJson<CoverageResp>(`map/coverage?window=${mapWindow}`),
    enabled: showCoverage,
    staleTime: 60_000,
  });

  // VDL2 overlay data — only fetched while the toggle is on. Kept entirely
  // separate from the live snapshot query so the hot 10s map poll is untouched.
  const vdl2ActiveQ = useQuery<Vdl2ActiveResponse>({
    queryKey: ['map-vdl2-active'],
    queryFn: () => apiJson<Vdl2ActiveResponse>('vdl2/active'),
    enabled: showVdl2 && vdl2Available,
    refetchInterval: 30_000,
    staleTime: 30_000,
  });

  const vdl2PositionsQ = useQuery<Vdl2PositionsResponse>({
    queryKey: ['map-vdl2-positions', VDL2_MAP_WINDOW_MIN],
    queryFn: () => apiJson<Vdl2PositionsResponse>(`vdl2/positions?minutes=${VDL2_MAP_WINDOW_MIN}`),
    enabled: showVdl2 && vdl2Available,
    refetchInterval: 30_000,
    staleTime: 30_000,
  });

  // Set of recently-transmitting airframes, for the LiveMap "talking now" ring.
  const acarsActive = showVdl2 && vdl2ActiveQ.data ? new Set(vdl2ActiveQ.data.icao_hex) : undefined;

  // If the feature goes unavailable while the overlay is on, drop it — otherwise
  // the toggle pill (gated on availability) disappears and strands a stale layer
  // the user can no longer turn off. React's render-phase "adjust state on prop
  // change" pattern (no effect — matches MapCommandBar's prevMode idiom).
  const [prevVdl2Available, setPrevVdl2Available] = useState(vdl2Available);
  if (vdl2Available !== prevVdl2Available) {
    setPrevVdl2Available(vdl2Available);
    if (!vdl2Available && showVdl2) setShowVdl2(false);
  }

  const aircraft = snapshotData?.aircraft ?? [];

  return {
    snapshot,
    snapshotData,
    heatmapQ,
    coverageQ,
    vdl2ActiveQ,
    vdl2PositionsQ,
    vdl2Available,
    showHeatmap,
    setShowHeatmap,
    showCoverage,
    setShowCoverage,
    showVdl2,
    setShowVdl2,
    mapWindow,
    setMapWindow,
    aircraft,
    acarsActive,
  };
}
