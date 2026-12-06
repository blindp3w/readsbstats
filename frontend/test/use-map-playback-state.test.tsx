/**
 * useMapPlaybackState transition coverage (audit 2026-06-20 gap). The pure
 * mapTime helpers were tested, but the hook's mode transitions + seek direction
 * weren't. The interval-driven rewind tick (A2611-21) is covered with fake
 * timers at the bottom of this file.
 */
import { describe, it, expect, vi, afterEach } from 'vitest';
import { renderHook, act } from '@testing-library/react';
import { useMapPlaybackState } from '@/hooks/useMapPlaybackState';

const MAX_REWIND = 86400; // 1 day
const MARGIN = 60; // HISTORY_EDGE_MARGIN_SEC: stay inside the server's history limit

describe('useMapPlaybackState', () => {
  it('handleModeChange switches modes; onJumpNow returns to live', () => {
    const { result } = renderHook(() => useMapPlaybackState(MAX_REWIND));
    expect(result.current.mode).toBe('live');
    act(() => result.current.handleModeChange('rewind'));
    expect(result.current.mode).toBe('rewind');
    act(() => result.current.handleModeChange('hist'));
    expect(result.current.mode).toBe('hist');
    act(() => result.current.onJumpNow());
    expect(result.current.mode).toBe('live');
  });

  it('onSeek in rewind: delta>0 goes back (offset grows), delta<0 advances; clamped to [0, max]', () => {
    const { result } = renderHook(() => useMapPlaybackState(MAX_REWIND));
    act(() => result.current.handleModeChange('rewind'));
    act(() => result.current.onSeek(600));
    expect(result.current.rewindOffsetSec).toBe(600);
    act(() => result.current.onSeek(-600));
    expect(result.current.rewindOffsetSec).toBe(0);
    act(() => result.current.onSeek(-600));   // clamp at 0 (lower bound)
    expect(result.current.rewindOffsetSec).toBe(0);
    act(() => result.current.onSeek(MAX_REWIND + 600));  // clamp at max-margin (upper bound)
    expect(result.current.rewindOffsetSec).toBe(MAX_REWIND - MARGIN);
  });

  it('rewind scrubMax is one margin inside the max rewind window', () => {
    const { result } = renderHook(() => useMapPlaybackState(MAX_REWIND));
    act(() => result.current.handleModeChange('rewind'));
    expect(result.current.scrubMax).toBe(MAX_REWIND - MARGIN);
  });
});

// A2612-09 — reaching the oldest end of the history must never send an `at`
// older than the server accepts (HTTP 400). Fake timers advance Date too, so
// real time passing while the position is paused is simulated.
describe('useMapPlaybackState oldest-edge bounds (A2612-09)', () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  const nowS = () => Math.floor(Date.now() / 1000);
  const oldestAllowed = () => nowS() - MAX_REWIND + MARGIN;

  function startHistAtOldest() {
    const hook = renderHook(() => useMapPlaybackState(MAX_REWIND));
    act(() => hook.result.current.handleModeChange('hist'));
    act(() => hook.result.current.onSeek(MAX_REWIND * 2)); // back past the limit
    return hook;
  }

  it('HIST seek past the limit lands one margin inside it', () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-06-05T12:00:00Z'));
    const { result } = startHistAtOldest();
    expect(result.current.histAt).toBe(oldestAllowed());
  });

  it('HIST forward seek after drifting at the edge moves from the displayed time', () => {
    // Branch review: onSeek used the raw (pre-clamp) state, so after parking
    // at the edge the first forward clicks only caught up with the drift.
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-06-05T12:00:00Z'));
    const { result } = startHistAtOldest();
    act(() => {
      vi.advanceTimersByTime(600_000); // parked 10 min; the edge (and histAt) moved on
    });
    const before = result.current.histAt!;
    act(() => result.current.onSeek(-600)); // +10 min
    expect(result.current.histAt).toBe(before + 600);
  });

  it('HIST paused at the oldest edge stays in bounds as real time passes', () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-06-05T12:00:00Z'));
    const { result } = startHistAtOldest();
    act(() => {
      vi.advanceTimersByTime(10_000); // nowSec refresh tick
    });
    expect(result.current.histAt).not.toBeNull();
    expect(result.current.histAt!).toBeGreaterThanOrEqual(oldestAllowed());
    expect(result.current.histAt!).toBeGreaterThan(nowS() - MAX_REWIND);
  });

  it('HIST scrubMin is one margin inside the limit', () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-06-05T12:00:00Z'));
    const { result } = startHistAtOldest();
    // TZ is pinned to UTC and noon leaves the oldest edge inside the day window.
    expect(result.current.scrubMin).toBe(result.current.nowSec - MAX_REWIND + MARGIN);
  });

  it('HIST -> rewind from the oldest edge caps the offset one margin inside the limit', () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-06-05T12:00:00Z'));
    const { result } = startHistAtOldest();
    act(() => {
      vi.advanceTimersByTime(5_000); // clock moves on, nowSec (10 s refresh) is stale
    });
    act(() => result.current.handleModeChange('rewind'));
    expect(result.current.mode).toBe('rewind');
    expect(result.current.rewindOffsetSec).toBe(MAX_REWIND - MARGIN);
  });

  it('HIST playback tick re-clamps against the fresh oldest edge', () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-06-05T12:00:00Z'));
    const { result } = startHistAtOldest();
    act(() => {
      vi.advanceTimersByTime(5_000); // paused: the raw position falls behind the edge
    });
    act(() => result.current.setPlaying(true));
    act(() => {
      vi.advanceTimersByTime(1_000); // one tick at 1x
    });
    expect(result.current.mode).toBe('hist');
    expect(result.current.histAt!).toBeGreaterThanOrEqual(oldestAllowed());
  });
});

// A2611-21 — Rewind plays at the chosen speed, not speed+1. The viewed time is
// now - offset and `now` already advances 1 s/s, so the tick only has to move
// the offset by (speed - 1) s per real second: 1x = real time with a constant
// lag (never catches up on its own), 2x/5x/10x catch up to live.
describe('useMapPlaybackState rewind playback tick', () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  function startRewind(offsetSec: number, speed: 1 | 2 | 5 | 10) {
    const hook = renderHook(() => useMapPlaybackState(MAX_REWIND));
    act(() => hook.result.current.handleModeChange('rewind'));
    act(() => hook.result.current.onSeek(offsetSec));
    act(() => hook.result.current.setSpeed(speed));
    act(() => hook.result.current.setPlaying(true));
    return hook;
  }

  // The offset staying put is correct; that the VIEWED time still advances (the
  // snapshot refetches each tick) is covered in map-data-rewind-refetch.test.tsx.
  it('1x: 10 s of playback leaves the offset unchanged (constant lag)', () => {
    vi.useFakeTimers();
    const { result } = startRewind(600, 1);
    act(() => {
      vi.advanceTimersByTime(10_000);
    });
    expect(result.current.rewindOffsetSec).toBe(600);
    expect(result.current.mode).toBe('rewind');
    expect(result.current.playing).toBe(true);
  });

  it('2x: 10 s of playback shrinks the offset by 10', () => {
    vi.useFakeTimers();
    const { result } = startRewind(600, 2);
    act(() => {
      vi.advanceTimersByTime(10_000);
    });
    expect(result.current.rewindOffsetSec).toBe(590);
  });

  it('10x: advances 9 s per real second', () => {
    vi.useFakeTimers();
    const { result } = startRewind(600, 10);
    act(() => {
      vi.advanceTimersByTime(10_000);
    });
    expect(result.current.rewindOffsetSec).toBe(510);
  });

  it('reaching offset 0 switches to live and stops playing', () => {
    vi.useFakeTimers();
    const { result } = startRewind(5, 2);
    act(() => {
      vi.advanceTimersByTime(6_000);
    });
    expect(result.current.rewindOffsetSec).toBe(0);
    expect(result.current.mode).toBe('live');
    expect(result.current.playing).toBe(false);
  });
});
