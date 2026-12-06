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

// True when the viewport is below Tailwind's `md` breakpoint. Tailwind v4 `md:`
// is `min-width: 48rem`, and rem in a media query follows the browser's default
// font size, so this must be rem too (a px `max-width: 767px` diverged from the
// md: variants whenever that default isn't 16 px, plus a sub-pixel band). The
// exact negation of `(min-width: 48rem)`; Level 3 `not all and (…)` rather than
// the `width <` range syntax, for older Safari. Same rule as BELOW_SM_QUERY.
export const MOBILE_QUERY = 'not all and (min-width: 48rem)';

export function useIsMobile(): boolean {
  return useMatchMedia(MOBILE_QUERY);
}

// Tailwind v4 `sm:` is `min-width: 40rem` (rem, like MOBILE_QUERY above).
export const SM_QUERY = '(min-width: 40rem)';

// Tailwind v4 `xl:` is `min-width: 80rem`. Used to mount exactly one of two
// responsive layouts instead of rendering both and hiding one with CSS.
export const XL_QUERY = '(min-width: 80rem)';
