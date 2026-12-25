// useMapDataQueries — Rewind playback must keep the snapshot advancing.
//
// At 1x the rewind offset is constant (viewed time = now - offset, now advances
// 1 s/s), so the snapshot query key never changes. Without a timer the map sat
// frozen while "playing". The query now refetches on the playback tick while
// rewind is playing at 1x; 2x/5x/10x change the key every tick instead.

import { describe, it, expect, vi, beforeEach, afterEach, type Mock } from 'vitest';
import React from 'react';
import { renderHook, act } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

vi.mock('@/lib/api', () => ({ apiJson: vi.fn() }));

import { apiJson } from '@/lib/api';
import { useMapDataQueries } from '@/hooks/useMapDataQueries';
import { useMapPlaybackState } from '@/hooks/useMapPlaybackState';

const apiJsonMock = apiJson as Mock;
const MAX_REWIND = 86400;

function makeWrapper() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  return ({ children }: { children: React.ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
}

function snapshotAts(): number[] {
  return apiJsonMock.mock.calls
    .map((c) => String(c[0]))
    .filter((p) => p.startsWith('map/snapshot'))
    .map((p) => Number(new URLSearchParams(p.split('?')[1]).get('at')));
}

function useBoth() {
  const playback = useMapPlaybackState(MAX_REWIND);
  const data = useMapDataQueries(playback);
  // Read while rendering, like the page: TanStack Query only re-renders for
  // the fields that were read.
  const failed = data.snapshot.isError;
  return { playback, data, failed };
}

beforeEach(() => {
  vi.useFakeTimers();
  apiJsonMock.mockReset();
  apiJsonMock.mockImplementation((path: string) => {
    if (path.startsWith('map/snapshot')) {
      return Promise.resolve({
        at: 0,
        is_live: false,
        receiver_lat: null,
        receiver_lon: null,
        aircraft: [],
      });
    }
    return Promise.resolve({});
  });
});

afterEach(() => {
  vi.useRealTimers();
});

// One act per second so React renders (and the query observer re-evaluates its
// key / refetch interval) between ticks, as in the browser.
async function advanceSeconds(n: number) {
  for (let i = 0; i < n; i++) {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_000);
    });
  }
}

async function startRewind(speed: 1 | 2 | 5 | 10) {
  const hook = renderHook(() => useBoth(), { wrapper: makeWrapper() });
  act(() => hook.result.current.playback.handleModeChange('rewind'));
  act(() => hook.result.current.playback.onSeek(600));
  act(() => hook.result.current.playback.setSpeed(speed));
  await act(async () => {
    await vi.advanceTimersByTimeAsync(0);
  });
  return hook;
}

describe('useMapDataQueries rewind refetch', () => {
  it('1x playing: snapshot refetches each tick with a strictly increasing `at`', async () => {
    const { result } = await startRewind(1);
    const before = snapshotAts().length;
    act(() => result.current.playback.setPlaying(true));
    await advanceSeconds(3);
    const ats = snapshotAts().slice(before);
    expect(ats.length).toBeGreaterThanOrEqual(2);
    for (let i = 1; i < ats.length; i++) expect(ats[i]).toBeGreaterThan(ats[i - 1]);
    // constant lag: offset unchanged
    expect(result.current.playback.rewindOffsetSec).toBe(600);
  });

  it('1x paused: no timer-driven snapshot refetch', async () => {
    await startRewind(1);
    const before = snapshotAts().length;
    await advanceSeconds(5);
    expect(snapshotAts().length).toBe(before);
  });

  it('2x playing: exactly one fetch per tick (key change, no extra timer fetch)', async () => {
    const { result } = await startRewind(2);
    const before = snapshotAts().length;
    act(() => result.current.playback.setPlaying(true));
    await advanceSeconds(3);
    const ats = snapshotAts().slice(before);
    expect(ats.length).toBe(3);
    for (let i = 1; i < ats.length; i++) expect(ats[i]).toBeGreaterThan(ats[i - 1]);
  });
});

// Branch review (A2612-09 follow-up): the exposed histAt is re-clamped on every
// nowSec tick, so keying the snapshot on it refetched (and, with no
// placeholderData outside Live, blanked the map) every 10 s while parked at the
// oldest edge. The key uses the raw HIST time; `at` is clamped with a fresh
// clock when a fetch actually runs.
describe('useMapDataQueries — HIST parked at the oldest edge', () => {
  it('keeps one snapshot while parked and sends an in-bounds at', async () => {
    vi.setSystemTime(new Date('2026-06-05T12:00:00Z'));
    const hook = renderHook(() => useBoth(), { wrapper: makeWrapper() });
    act(() => hook.result.current.playback.handleModeChange('hist'));
    act(() => hook.result.current.playback.onSeek(MAX_REWIND * 2)); // to the oldest edge
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    const fetched = snapshotAts().length;
    expect(fetched).toBeGreaterThan(0);
    const now = Math.floor(Date.now() / 1000);
    expect(snapshotAts().at(-1)!).toBeGreaterThan(now - MAX_REWIND);

    await advanceSeconds(30); // three nowSec ticks
    expect(snapshotAts().length).toBe(fetched);
  });
});

// A2612-45: Live mode polls the snapshot every 10 s (and only while the tab is
// visible — refetchIntervalInBackground is false).
describe('useMapDataQueries — Live polling', () => {
  it('refetches the snapshot every 10 s in live mode', async () => {
    expect(document.visibilityState).toBe('visible');
    const hook = renderHook(() => useBoth(), { wrapper: makeWrapper() });
    expect(hook.result.current.playback.mode).toBe('live');
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    const initial = snapshotAts().length;
    expect(initial).toBe(1);

    await advanceSeconds(9);
    expect(snapshotAts().length).toBe(initial); // not before the interval elapses
    await advanceSeconds(1);
    expect(snapshotAts().length).toBe(initial + 1);
    await advanceSeconds(10);
    expect(snapshotAts().length).toBe(initial + 2);
  });
});

// A2612-61: every tick of HIST playback (and of rewind above 1x) has its own
// query key. The map went blank until each answer arrived, and an open aircraft
// panel closed.
describe('useMapDataQueries: playback with a slow server', () => {
  const plane = { flight_id: 7, icao_hex: '3c1234' };

  function slowServer(ms: number) {
    let running = 0;
    const stats = { most: 0 };
    apiJsonMock.mockImplementation(async (path: string) => {
      if (!path.startsWith('map/snapshot')) return {};
      stats.most = Math.max(stats.most, ++running);
      await new Promise((done) => setTimeout(done, ms));
      running--;
      return { at: 0, is_live: false, receiver_lat: null, receiver_lon: null, aircraft: [plane] };
    });
    return stats;
  }

  async function startHist(speed: 1 | 2 | 5 | 10) {
    vi.setSystemTime(new Date('2026-06-05T12:00:00Z'));
    const hook = renderHook(() => useBoth(), { wrapper: makeWrapper() });
    act(() => hook.result.current.playback.handleModeChange('hist'));
    act(() => hook.result.current.playback.setSpeed(speed));
    await advanceSeconds(5);
    expect(hook.result.current.data.aircraft).toHaveLength(1);
    return hook;
  }

  it('keeps the aircraft on the map while playing and after a pause', async () => {
    slowServer(700);
    const { result } = await startHist(5);
    act(() => result.current.playback.setPlaying(true));
    for (let i = 0; i < 40; i++) {
      await act(async () => {
        await vi.advanceTimersByTimeAsync(100);
      });
      expect(result.current.data.aircraft).toHaveLength(1);
    }
    await advanceSeconds(1); // a new fetch has just started
    act(() => result.current.playback.setPlaying(false));
    expect(result.current.data.snapshot.isFetching).toBe(true);
    expect(result.current.data.aircraft).toHaveLength(1);
  });

  it('waits for the running fetch and still plays at the chosen speed', async () => {
    const server = slowServer(2_500);
    const { result } = await startHist(10);
    const start = result.current.playback.histAt!;
    const before = snapshotAts().length;
    server.most = 0; // Live and the first HIST request overlap
    act(() => result.current.playback.setPlaying(true));
    await advanceSeconds(30);
    expect(server.most).toBe(1); // never two at once
    const ats = snapshotAts().slice(before);
    expect(ats.length).toBeGreaterThanOrEqual(9);
    expect(ats.length).toBeLessThanOrEqual(11);
    expect(ats.at(-1)! - start).toBeGreaterThanOrEqual(270); // 30 s at 10x
    expect(ats.at(-1)! - start).toBeLessThanOrEqual(300);
  });

  it('rewind keeps its speed as well', async () => {
    slowServer(2_500);
    const { result } = await startRewind(10);
    await advanceSeconds(5);
    act(() => result.current.playback.setPlaying(true));
    await advanceSeconds(30);
    // 9 s per second of extra progress; the last steps may still be pending.
    expect(result.current.playback.rewindOffsetSec).toBeLessThanOrEqual(600 - 243);
    expect(result.current.playback.rewindOffsetSec).toBeGreaterThanOrEqual(600 - 270);
  });

  it('a manual jump still clears the map until the new moment has loaded', async () => {
    slowServer(700);
    const { result } = await startHist(1);
    act(() => result.current.playback.setPlaying(true));
    await advanceSeconds(3);
    act(() => result.current.playback.onSeek(1800));
    expect(result.current.data.aircraft).toHaveLength(0);
    await advanceSeconds(1);
    expect(result.current.data.aircraft).toHaveLength(1);
  });

  it('playing before a jump has loaded does not bring the old aircraft back', async () => {
    slowServer(2_800);
    const { result } = await startHist(5);
    act(() => result.current.playback.onSeek(1800));
    act(() => result.current.playback.setPlaying(true));
    for (let i = 0; i < 2; i++) {
      expect(result.current.data.aircraft).toHaveLength(0);
      await advanceSeconds(1);
    }
    await advanceSeconds(2);
    expect(result.current.data.aircraft).toHaveLength(1);
  });

  it('"Now" does not show the past under LIVE', async () => {
    slowServer(700);
    // HIST from the start, so that there is no earlier live picture to show.
    vi.setSystemTime(new Date('2026-06-05T12:00:00Z'));
    const { result } = renderHook(() => useBoth(), { wrapper: makeWrapper() });
    act(() => result.current.playback.handleModeChange('hist'));
    await advanceSeconds(2);
    expect(result.current.data.aircraft).toHaveLength(1);
    act(() => result.current.playback.onJumpNow());
    expect(result.current.data.aircraft).toHaveLength(0);
  });

  it('a request left behind by a jump does not hold playback up', async () => {
    slowServer(100);
    const { result } = await startHist(10);
    const answer = apiJsonMock.getMockImplementation()!;
    let signal: AbortSignal | undefined;
    apiJsonMock.mockImplementationOnce((_path: string, init?: RequestInit) => {
      signal = init?.signal ?? undefined;
      return new Promise(() => {}); // never answers
    });
    act(() => result.current.playback.onSeek(1800));
    await advanceSeconds(1);
    apiJsonMock.mockImplementation(answer);
    act(() => result.current.playback.onSeek(600));
    await advanceSeconds(1);
    expect(signal?.aborted).toBe(true);
    const start = result.current.playback.histAt!;
    act(() => result.current.playback.setPlaying(true));
    await advanceSeconds(10);
    expect(result.current.playback.histAt! - start).toBeGreaterThanOrEqual(90);
  });

  it('a failed step keeps the aircraft and reports the error', async () => {
    slowServer(100);
    const { result } = await startHist(5);
    act(() => result.current.playback.setPlaying(true));
    await advanceSeconds(2);
    apiJsonMock.mockImplementation(() => Promise.reject(new Error('HTTP 504')));
    await advanceSeconds(1);
    await act(() => vi.advanceTimersByTimeAsync(50));
    expect(result.current.failed).toBe(true);
    expect(result.current.data.aircraft).toHaveLength(1);
    expect(result.current.data.snapshotData).toBeTruthy();
    // ... but a jump away from it starts empty.
    act(() => result.current.playback.onSeek(1800));
    expect(result.current.data.aircraft).toHaveLength(0);
  });
});
