// Sort keys of the flights table, shared by FlightsTable, /history and
// /aircraft/:icao. Lives outside FlightsTable.tsx because
// react-refresh/only-export-components forbids exporting arrays/functions
// from a component file. The backend accepts every key listed here.
export const ALL_SORT_KEYS = [
  'first_seen',
  'icao_hex',
  'callsign',
  'registration',
  'aircraft_type',
  'primary_source',
  'duration_sec',
  'max_alt_baro',
  'max_gs',
  'max_distance_nm',
  'total_positions',
  'origin_icao',
] as const;

export type SortKey = (typeof ALL_SORT_KEYS)[number];

export function isSortKey(s: string): s is SortKey {
  return (ALL_SORT_KEYS as readonly string[]).includes(s);
}
