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
  return { playback, data };
}

beforeEach(() => {
  vi.useFakeTimers();
  apiJsonMock.mockReset();
  apiJsonMock.mockImplementation((path: string) => {
    if (path.startsWith('map/snapshot')) {
      return Promise.resolve({
        at: 0, is_live: false, receiver_lat: null, receiver_lon: null, aircraft: [],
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
