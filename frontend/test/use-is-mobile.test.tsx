// hooks/useIsMobile.ts — viewport breakpoint tracking via matchMedia.
//
// Contract: initial value reflects the current media-query state, a `change`
// event flips it without remount (orientation change / window resize), and
// the listener is removed on unmount.

import { describe, it, expect } from 'vitest';
import { renderHook, act } from '@testing-library/react';
import { MOBILE_QUERY, useIsMobile } from '@/hooks/useIsMobile';

function installMatchMedia(initialMatches: boolean) {
  let matches = initialMatches;
  const listeners = new Set<() => void>();
  const queries: string[] = [];
  const mql = {
    get matches() {
      return matches;
    },
    media: MOBILE_QUERY,
    onchange: null,
    addEventListener: (_type: string, fn: () => void) => listeners.add(fn),
    removeEventListener: (_type: string, fn: () => void) => listeners.delete(fn),
    addListener: () => {},
    removeListener: () => {},
    dispatchEvent: () => false,
  };
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    value: (query: string) => {
      queries.push(query);
      return mql;
    },
  });
  return {
    listeners,
    queries,
    setMatches(v: boolean) {
      matches = v;
      listeners.forEach((fn) => fn());
    },
  };
}

describe('MOBILE_QUERY', () => {
  it('is the exact negation of Tailwind md: (min-width: 48rem), in rem', () => {
    // A px `max-width: 767px` diverged from the md: variants when the browser's
    // default font size isn't 16 px, plus a sub-pixel band (A2611-R15).
    expect(MOBILE_QUERY).toBe('not all and (min-width: 48rem)');
  });

  it('is the query the hook subscribes to', () => {
    const mm = installMatchMedia(false);
    renderHook(() => useIsMobile());
    expect(mm.queries.length).toBeGreaterThan(0);
    expect(new Set(mm.queries)).toEqual(new Set([MOBILE_QUERY]));
  });
});

describe('useIsMobile', () => {
  it('is false on a desktop viewport', () => {
    installMatchMedia(false);
    const { result } = renderHook(() => useIsMobile());
    expect(result.current).toBe(false);
  });

  it('is true when the query matches at mount', () => {
    installMatchMedia(true);
    const { result } = renderHook(() => useIsMobile());
    expect(result.current).toBe(true);
  });

  it('updates without remount when the breakpoint flips', () => {
    const mm = installMatchMedia(false);
    const { result } = renderHook(() => useIsMobile());
    expect(result.current).toBe(false);

    act(() => mm.setMatches(true));
    expect(result.current).toBe(true);

    act(() => mm.setMatches(false));
    expect(result.current).toBe(false);
  });

  it('removes its change listener on unmount', () => {
    const mm = installMatchMedia(false);
    const { unmount } = renderHook(() => useIsMobile());
    expect(mm.listeners.size).toBe(1);
    unmount();
    expect(mm.listeners.size).toBe(0);
  });
});
