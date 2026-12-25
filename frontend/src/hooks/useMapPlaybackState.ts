import { useEffect, useMemo, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { useFormat } from '@/hooks/useFormat';
import { type Mode } from '@/components/map/MapModeControl';
import { type PlaybackSpeed } from '@/components/map/MapRewindControls';
import {
  clampHist,
  composeUnix,
  describeRewind,
  oldestOffsetSec,
  pad2,
  startOfDayLocal,
  unixToHHMM,
  unixToISO,
} from '@/lib/mapTime';

export const PLAYBACK_TICK_MS = 1000; // 1 s real time per tick
export const MAP_SNAPSHOT_KEY = 'map-snapshot';

// HIST default time-of-day when the user picks a date without touching the
// time picker. Noon catches the busy mid-day window for most receivers.
const HIST_DEFAULT_HOUR = 12;

export interface MapPlaybackState {
  // raw state
  mode: Mode;
  rewindOffsetSec: number;
  histAt: number | null;
  // HIST time as last set (before the render-time re-clamp). The snapshot query
  // keys on it so a parked position doesn't refetch on every nowSec tick.
  histAtRaw: number | null;
  maxRewindSec: number;
  playing: boolean;
  // Since the last manual jump the position only moved by playback: show the
  // previous snapshot until the next one arrives.
  keepPicture: boolean;
  speed: PlaybackSpeed;
  nowSec: number;
  // setters surfaced for the page's command-bar wiring
  setSpeed: (next: PlaybackSpeed) => void;
  setPlaying: (next: boolean | ((v: boolean) => boolean)) => void;
  // handlers
  handleModeChange: (next: Mode) => void;
  onScrubChange: (next: number) => void;
  onSeek: (deltaSec: number) => void;
  onJumpNow: () => void;
  onHistDateChange: (nextISO: string) => void;
  onHistTimeChange: (nextHHMM: string) => void;
  // derived
  scrubMin: number;
  scrubMax: number;
  scrubValue: number;
  rewindLabel: string;
  histDateISO: string;
  histTimeHHMM: string;
}

// Owns all map playback state + transitions, extracted verbatim from
// pages/Map.tsx. Takes `maxRewindSec` (from useMapSettings) so the page can wire
// it before useMapDataQueries (which needs the playback state for the snapshot
// query key) — breaking the settings↔playback↔data cycle.
export function useMapPlaybackState(maxRewindSec: number): MapPlaybackState {
  const { fmtTs } = useFormat();
  const queryClient = useQueryClient();

  // ── core state ─────────────────────────────────────────────────────────
  const [mode, setMode] = useState<Mode>('live');
  const [rewindOffsetSec, setRewindOffsetSec] = useState(0);
  const [histAtRaw, setHistAt] = useState<number | null>(null);

  // ── playback ──────────────────────────────────────────────────────────
  const [playing, setPlayingRaw] = useState(false);
  const [keepPicture, setKeepPicture] = useState(false);
  const [speed, setSpeed] = useState<PlaybackSpeed>(1);

  const setPlaying: MapPlaybackState['setPlaying'] = (next) => {
    setPlayingRaw(next);
    setKeepPicture(true); // stays on after a pause: that fetch may still run
  };
  // Every jump by hand goes through here.
  const stopForJump = () => {
    setPlayingRaw(false);
    setKeepPicture(false);
  };

  // `nowSec` (epoch seconds) drives the scrubber bounds. It must advance over
  // real time so the user can always scrub up to the present, but reading
  // `Date.now()` during render is impure (react-hooks/purity) and produced a
  // fresh value every render. Hold it in state and refresh on an interval —
  // 10 s matches the live snapshot poll; bounds a few seconds stale are
  // imperceptible against a multi-hour HIST window.
  const [nowSec, setNowSec] = useState(() => Math.floor(Date.now() / 1000));
  useEffect(() => {
    const tick = () => setNowSec(Math.floor(Date.now() / 1000));
    tick();
    const id = window.setInterval(tick, 10_000);
    return () => window.clearInterval(id);
  }, []);

  // A paused HIST position drifts toward the oldest edge as real time passes
  // (the bound moves with `nowSec`). Re-clamp during render rather than in an
  // effect (react-hooks/set-state-in-effect): the exposed `histAt` (hence the
  // snapshot query key) is always in bounds. At the edge the key then moves
  // with `nowSec`, i.e. one refetch per 10 s refresh, and never a 400. (A2612-09)
  const histAt = histAtRaw == null ? null : clampHist(histAtRaw, nowSec, maxRewindSec);

  // ── playback tick — advance scrub forward per real second ──────────────
  useEffect(() => {
    if (!playing) return;
    if (mode === 'live') return;
    let ticks = 0;
    const id = window.setInterval(() => {
      // A slow server must not collect requests: wait for the running one, then
      // move by the whole time that has passed, which keeps the speed.
      ticks += 1;
      if (queryClient.isFetching({ queryKey: [MAP_SNAPSHOT_KEY] }) > 0) return;
      const elapsedSec = ticks * (PLAYBACK_TICK_MS / 1000);
      ticks = 0;
      if (mode === 'rewind') {
        setRewindOffsetSec((v) => {
          // Viewed time = now - offset, and `now` already advances 1 s/s, so
          // the offset only shrinks by the EXTRA (speed - 1) s per real second:
          // 1x = real time at a constant lag (never catches up by itself),
          // 2x/5x/10x close the gap at 1/4/9 s per second. (A2611-21)
          const next = Math.max(0, v - (speed - 1) * elapsedSec);
          if (next === 0) {
            // Reached now — switch back to live and stop the timer.
            setPlayingRaw(false);
            setMode('live');
          }
          return next;
        });
      } else {
        // HIST: advance histAt forward toward now. Audit 2026-06-01 S:
        // on catch-up, mirror the rewind branch and flip back to 'live'
        // (otherwise the UI sat in HIST mode with playback stopped).
        // Clamp the non-terminal advance against the same fresh clock used
        // for the catch-up check (clampHist's bounds) to avoid one-tick
        // overshoot, and to pull a position that drifted behind the oldest
        // edge while paused back inside it (A2612-09).
        setHistAt((v) => {
          if (v == null) return v;
          const nowSec = Math.floor(Date.now() / 1000);
          const next = v + speed * elapsedSec;
          if (next >= nowSec) {
            setPlayingRaw(false);
            setMode('live');
            return nowSec;
          }
          return clampHist(next, nowSec, maxRewindSec);
        });
      }
    }, PLAYBACK_TICK_MS);
    return () => window.clearInterval(id);
  }, [playing, mode, speed, maxRewindSec, queryClient]);

  // ── mode-transition side effects ──────────────────────────────────────
  const handleModeChange = (next: Mode) => {
    if (next === mode) return;
    const nowSec = Math.floor(Date.now() / 1000);

    if (next === 'live') {
      setRewindOffsetSec(0);
      setHistAt(null);
      stopForJump();
      setMode('live');
      return;
    }

    if (next === 'rewind') {
      // If coming from HIST with a chosen time, preserve it as an offset.
      if (mode === 'hist' && histAt != null) {
        // Capped one margin inside the server's history limit (A2612-09).
        setRewindOffsetSec(Math.min(oldestOffsetSec(maxRewindSec), Math.max(0, nowSec - histAt)));
        setHistAt(null);
      }
      stopForJump();
      setMode('rewind');
      return;
    }

    // next === 'hist'
    if (mode === 'rewind' && rewindOffsetSec > 0) {
      setHistAt(nowSec - rewindOffsetSec);
      setRewindOffsetSec(0);
    } else {
      // Default to 1h ago so the map renders immediately on entry.
      setHistAt(nowSec - 3600);
    }
    stopForJump();
    setMode('hist');
  };

  // ── HIST date/time derivation ─────────────────────────────────────────
  const histDateISO = histAt != null ? unixToISO(histAt) : '';
  const histTimeHHMM = histAt != null ? unixToHHMM(histAt) : '';

  const onHistDateChange = (nextISO: string) => {
    const time = histAt != null ? unixToHHMM(histAt) : `${pad2(HIST_DEFAULT_HOUR)}:00`;
    const composed = composeUnix(nextISO, time);
    if (composed == null) return;
    setHistAt(clampHist(composed, nowSec, maxRewindSec));
    stopForJump();
  };
  const onHistTimeChange = (nextHHMM: string) => {
    const date = histAt != null ? unixToISO(histAt) : unixToISO(nowSec);
    const composed = composeUnix(date, nextHHMM);
    if (composed == null) return;
    setHistAt(clampHist(composed, nowSec, maxRewindSec));
    stopForJump();
  };

  // ── Scrubber bounds + label per mode ──────────────────────────────────
  const { scrubMin, scrubMax, scrubValue, rewindLabel } = useMemo(() => {
    if (mode === 'hist' && histAt != null) {
      const dayStart = startOfDayLocal(histAt);
      const dayEnd = dayStart + 86400 - 1;
      const min = Math.max(dayStart, nowSec - oldestOffsetSec(maxRewindSec));
      const max = Math.min(dayEnd, nowSec);
      return {
        scrubMin: min,
        scrubMax: max,
        scrubValue: Math.max(min, Math.min(max, histAt)),
        // The snapshot was loaded for the raw time; histAt drifts while parked.
        rewindLabel: fmtTs(histAtRaw),
      };
    }
    // rewind (or hist with no date — won't show Row 2 but compute anyway)
    return {
      scrubMin: 0,
      scrubMax: oldestOffsetSec(maxRewindSec),
      scrubValue: rewindOffsetSec,
      rewindLabel: describeRewind(rewindOffsetSec),
    };
  }, [mode, histAt, histAtRaw, rewindOffsetSec, maxRewindSec, nowSec, fmtTs]);

  // ── Bar callbacks ─────────────────────────────────────────────────────
  const onScrubChange = (next: number) => {
    if (mode === 'rewind') {
      setRewindOffsetSec(next);
    } else if (mode === 'hist') {
      setHistAt(clampHist(next, nowSec, maxRewindSec));
    }
    stopForJump();
  };
  const onSeek = (deltaSec: number) => {
    if (mode === 'rewind') {
      // delta>0 = go back; delta<0 = advance
      setRewindOffsetSec((v) => Math.max(0, Math.min(oldestOffsetSec(maxRewindSec), v + deltaSec)));
    } else if (mode === 'hist') {
      // Same convention as rewind: delta>0 = go back. hist stores an absolute
      // timestamp, so "back" means a smaller ts → subtract deltaSec.
      // Seek from the displayed (re-clamped) time, not the raw state: after
      // parking at the oldest edge the raw value lags behind it.
      if (histAt != null) setHistAt(clampHist(histAt - deltaSec, nowSec, maxRewindSec));
    }
    stopForJump();
  };
  const onJumpNow = () => {
    setRewindOffsetSec(0);
    setHistAt(null);
    setMode('live');
    stopForJump();
  };

  return {
    mode,
    rewindOffsetSec,
    histAt,
    histAtRaw,
    maxRewindSec,
    playing,
    keepPicture,
    speed,
    nowSec,
    setSpeed,
    setPlaying,
    handleModeChange,
    onScrubChange,
    onSeek,
    onJumpNow,
    onHistDateChange,
    onHistTimeChange,
    scrubMin,
    scrubMax,
    scrubValue,
    rewindLabel,
    histDateISO,
    histTimeHHMM,
  };
}
