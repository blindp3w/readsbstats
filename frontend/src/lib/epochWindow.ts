// Shared guard for the exact epoch window carried in the URL as
// `?from=<sec>&to=<sec>` (History page, Stats `useRange`). The backend takes
// `from: int`, so a bound must round-trip through String() as a plain decimal
// integer — Number.isInteger(1e30) is true but String(1e30) is "1e+30" (422),
// and fmtTs() of it renders "Invalid Date".

// Epoch SECONDS. The backend bounds `from`/`to` to ±1e10 (422 beyond, A2612-11),
// well inside the JS Date range (±8.64e12 s), so reject anything wider here and
// let the page fall back to its default range instead of showing an error.
const MAX_EPOCH_SECONDS = 1e10;

// Plain decimal integer only (negatives allowed — the backend accepts them).
// Hex ('0x10'), exponent ('1e3'), fractions and '+N' are rejected: the app never
// generates them, and Number() would silently coerce them (Number('0x10') === 16).
const DECIMAL_INT = /^-?\d+$/;

function parseBound(raw: string | null | undefined): number | null {
  if (raw == null) return null;
  const s = raw.trim();
  if (!DECIMAL_INT.test(s)) return null; // blank/whitespace = absent
  const n = Number(s);
  if (!Number.isSafeInteger(n) || Math.abs(n) > MAX_EPOCH_SECONDS) return null;
  return n;
}

/** Both bounds present, valid epoch seconds, and from < to; otherwise null. */
export function parseEpochWindow(
  fromRaw: string | null | undefined,
  toRaw: string | null | undefined,
): { from: number; to: number } | null {
  const from = parseBound(fromRaw);
  const to = parseBound(toRaw);
  if (from === null || to === null || from >= to) return null;
  return { from, to };
}
