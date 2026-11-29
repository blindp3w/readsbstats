import { useEffect, useState } from 'react';

// Tracks a CSS media query via matchMedia so flipping orientation or resizing
// the window across a breakpoint updates without remount. `query` is expected
// to be a constant per call site.
//
// SSR-safe: returns `false` on the server.
export function useMatchMedia(query: string): boolean {
  const [matches, setMatches] = useState(() => {
    if (typeof window === 'undefined' || !window.matchMedia) return false;
    return window.matchMedia(query).matches;
  });
  useEffect(() => {
    if (typeof window === 'undefined' || !window.matchMedia) return;
    const mq = window.matchMedia(query);
    const handler = () => setMatches(mq.matches);
    mq.addEventListener('change', handler);
    return () => mq.removeEventListener('change', handler);
  }, [query]);
  return matches;
}

// True when viewport is below Tailwind's `md` breakpoint (768 px).
const MOBILE_QUERY = '(max-width: 767px)';

export function useIsMobile(): boolean {
  return useMatchMedia(MOBILE_QUERY);
}
