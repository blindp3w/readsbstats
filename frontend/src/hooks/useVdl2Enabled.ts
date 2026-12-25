import { useQuery } from '@tanstack/react-query';
import { apiJson } from '@/lib/api';
import { filterFixesToFlight, vdl2FlightPositionWindow } from '@/lib/vdl2Points';
import type {
  HealthResponse,
  Settings,
  Vdl2Message,
  Vdl2MessagesResponse,
  Vdl2Position,
  Vdl2PositionsResponse,
} from '@/lib/types';

// Reads the VDL2 capability flag from /api/settings. Shares the ['settings']
// query key with App.tsx (seeded on boot) so this adds no extra request, and
// returns false while loading — callers render the no-VDL2 state until settings
// resolve. Drives the nav item + the Vdl2 page guard (config-level "is the
// feature turned on").
export function useVdl2Enabled(): boolean {
  return useVdl2EnabledState() === true;
}

// Tri-state view of the same config flag: null while settings are loading (or
// failed to load) — "unknown" — vs the real true/false once /api/settings has
// answered. For callers that must tell "known off" from "not known yet" (e.g.
// History skips a VDL2-only URL param only when the feature is KNOWN off).
export function useVdl2EnabledState(): boolean | null {
  const { data } = useQuery({
    queryKey: ['settings'],
    queryFn: () => apiJson<Settings>('settings'),
    staleTime: 60_000,
  });
  return data ? data.vdl2_enabled === true : null;
}

// Shared runtime-availability read from /api/health. Exposes the two INDEPENDENT
// capability bits plus loading state so callers can avoid an "unavailable" flash
// before the first health response lands. Shares the ['health'] query key (seeded
// in App.tsx on boot), so the bits are usually warm by the time a gated surface
// mounts.
//  - available       — vdl2.db is queryable (Messages tab / Stats VDL2 section)
//  - attachAvailable — the read-only ATTACH is usable (History "Has ACARS"
//                      filter + badge — a different bit: the web_conn can work
//                      while the cross-DB ATTACH fails, e.g. read-only mount).
//  - isError         — /api/health itself failed (status unknown), which is not
//                      the same as health answering with available=false.
// With `recheckMs` the hook asks again at that interval until VDL2 is available.
export function useVdl2Health({ recheckMs }: { recheckMs?: number } = {}): {
  available: boolean;
  attachAvailable: boolean;
  isLoading: boolean;
  isError: boolean;
} {
  const { data, isLoading, isError, errorUpdateCount } = useQuery({
    queryKey: ['health'],
    queryFn: () => apiJson<HealthResponse>('health'),
    staleTime: 30_000,
    refetchInterval: (q) =>
      recheckMs !== undefined && q.state.data?.vdl2?.available !== true ? recheckMs : false,
  });
  // A repeat after a failure is a new first load to TanStack Query. Still report
  // the failure meanwhile, or the page would blink on every check.
  const failedBefore = !data && errorUpdateCount > 0;
  return {
    available: data?.vdl2?.available === true,
    attachAvailable: data?.vdl2?.attach_available === true,
    isLoading: isLoading && !failedBefore,
    isError: isError || failedBefore,
  };
}

// Gate Messages/Stats surfaces (anything reading /api/vdl2/*) on this — false
// while loading, so callers should pair it with useVdl2Health().isLoading if a
// skeleton-vs-unavailable distinction matters.
export function useVdl2Available(): boolean {
  return useVdl2Health().available;
}

// Gate the History "Has ACARS" filter/badge on this — the flights query reads
// the cross-DB ATTACH, which can be unavailable even when `available` is true.
export function useVdl2AttachAvailable(): boolean {
  return useVdl2Health().attachAvailable;
}

// Widen a flight's [first_seen, last_seen] window by this much on each side so
// the detail-page panels catch OOOI/gate traffic just before pushback and after
// landing.
const VDL2_WINDOW_SLACK_SEC = 1800;

// Shared gate + scoped time window for the flight/aircraft detail VDL2 panels
// (AcarsPanel, OooiCard): runtime availability plus the slack-widened window.
// Keeps the SLACK + windowing in one place so the two panels can't drift.
export function useVdl2FlightWindow(
  firstSeen: number,
  lastSeen: number,
): { available: boolean; since: number; until: number } {
  return {
    available: useVdl2Available(),
    since: firstSeen - VDL2_WINDOW_SLACK_SEC,
    until: lastSeen + VDL2_WINDOW_SLACK_SEC,
  };
}

// Shared ACARS-messages query for one flight's (slack-widened) window. Both the
// detail-page AcarsPanel (the message list) and the flight header (the "ACARS"
// badge) call this; TanStack Query dedups the identical key into ONE request,
// so the badge and the panel can never disagree about whether a flight has
// ACARS. Returns `available` false (and empty messages) while VDL2 is off/loading.
export function useVdl2FlightMessages(
  icao: string,
  firstSeen: number,
  lastSeen: number,
): {
  available: boolean;
  isLoading: boolean;
  isSuccess: boolean;
  isError: boolean;
  error: unknown;
  messages: Vdl2Message[];
  hasMore: boolean;
} {
  const { available, since, until } = useVdl2FlightWindow(firstSeen, lastSeen);
  const q = useQuery({
    queryKey: ['vdl2-flight', icao, since, until],
    enabled: available && !!icao,
    queryFn: () => {
      const p = new URLSearchParams({
        since: String(since),
        until: String(until),
        limit: '100',
      });
      return apiJson<Vdl2MessagesResponse>(`vdl2/messages/${icao}?${p.toString()}`);
    },
    staleTime: 30_000,
  });
  return {
    available,
    isLoading: q.isLoading,
    isSuccess: q.isSuccess,
    isError: q.isError,
    error: q.error,
    messages: q.data?.messages ?? [],
    hasMore: q.data?.next_before_id != null,
  };
}

// ACARS-derived position fixes of one flight, for the route-map overlay and the
// winds-aloft table. Gated like every VDL2 surface — and additionally on the config
// flag — so a disabled/unavailable feature makes NO request. Asks for the flight
// ±10 min (clamped to the server's 48 h cap, see vdl2FlightPositionWindow), then
// keeps only fixes inside [firstSeen, lastSeen] so the airframe's previous/next leg
// doesn't leak onto this flight's map.
export function useVdl2FlightPositions(
  icao: string,
  firstSeen: number,
  lastSeen: number,
): { available: boolean; isLoading: boolean; isError: boolean; fixes: Vdl2Position[] } {
  const enabled = useVdl2Enabled();
  const available = useVdl2Available() && enabled;
  const { since, until } = vdl2FlightPositionWindow(firstSeen, lastSeen);
  const q = useQuery({
    queryKey: ['vdl2-flight-positions', icao, since, until],
    enabled: available && !!icao,
    queryFn: () => {
      const p = new URLSearchParams({ since: String(since), until: String(until) });
      return apiJson<Vdl2PositionsResponse>(`vdl2/positions/${icao}?${p.toString()}`);
    },
    staleTime: 60_000,
  });
  return {
    available,
    isLoading: q.isLoading,
    isError: q.isError,
    fixes: filterFixesToFlight(q.data?.points ?? [], firstSeen, lastSeen),
  };
}
