import { Link } from 'react-router-dom';
import { ChevronUpIcon, ChevronDownIcon } from '@radix-ui/react-icons';
import { Table, THead, TBody, TR, TH, TD } from '@/components/ui/Table';
import { Skeleton } from '@/components/ui/Skeleton';
import { Alert } from '@/components/ui/Alert';
import { Badge } from '@/components/ui/Badge';
import { FlagBadge, SourceBadge } from '@/components/FlagBadge';
import { fmtDur } from '@/lib/format';
import { useFormat } from '@/hooks/useFormat';
import { cn } from '@/lib/cn';
import { ALL_SORT_KEYS, type SortKey } from '@/components/flightsSort';

// Single source of truth for the flights table — used by /v2/history and
// /v2/aircraft/:icao. Sort + page is owned by the caller (URL-state) so the
// table is pure: receives state via props, emits state changes via callbacks.

// Brief M8.4: 3 px coloured left-border stripe on every row keyed to
// primary_source. The stripe goes on the FIRST <td>, not on <tr> — the
// underlying <table> uses `border-collapse` (ui/Table.tsx) which suppresses
// row-level borders. Stripe colour is also the visible source signal on
// mobile, where the Source column itself is hidden.
//
// IMPORTANT: this maps from `flights.primary_source` only, which collector.py
// _primary_source() coerces to one of 'adsb' | 'mlat' | 'mixed' | 'other'.
// Do NOT reuse this helper for `positions.source_type` (raw readsb values
// like 'adsb_icao_nt') — that taxonomy needs `startsWith('adsb')` instead,
// the way SourceBadge in FlagBadge.tsx handles it.
function stripeColor(source: string | null | undefined): string {
  if (!source) return 'var(--color-border-default)';
  const s = source.toLowerCase();
  if (s === 'adsb') return 'var(--color-success)';
  if (s === 'mlat') return 'var(--color-warn)';
  if (s === 'mixed') return 'var(--color-accent)';
  return 'var(--color-border-default)';
}

export interface Flight {
  id: number;
  icao_hex: string;
  callsign: string | null;
  registration: string | null;
  aircraft_type: string | null;
  type_desc?: string | null;
  flags: number;
  squawk?: string | null;
  primary_source: string | null;
  first_seen: number;
  last_seen: number;
  duration_sec: number;
  max_alt_baro: number | null;
  max_gs: number | null;
  max_distance_nm: number | null;
  total_positions: number;
  origin_icao?: string | null;
  dest_icao?: string | null;
  // Present only when RSBS_VDL2_ENABLED (computed by /api/flights). Absent → no
  // ACARS column rendered.
  has_acars?: 0 | 1;
}

export type { SortKey };

export type SortDir = 'asc' | 'desc';

interface ColDef {
  key: SortKey | null; // null = not sortable
  label: string;
  hideOnMobile?: boolean;
}

interface Props {
  flights: Flight[] | undefined;
  isLoading: boolean;
  error: Error | null;
  sortBy: SortKey;
  sortDir: SortDir;
  onSortChange: (key: SortKey, dir: SortDir) => void;
  // Columns whose key is not listed render as plain headers (no sort button,
  // no aria-sort). Defaults to every key. The Aircraft page drops icao_hex and
  // registration (constant for one airframe).
  sortableKeys?: readonly SortKey[];
}

export function FlightsTable({
  flights,
  isLoading,
  error,
  sortBy,
  sortDir,
  onSortChange,
  sortableKeys = ALL_SORT_KEYS,
}: Props) {
  // Subscribes to the units store. Every fmtAlt/fmtSpd/fmtDist call below
  // uses these closures; a unit toggle re-renders this component end-to-end.
  const { fmtAlt, fmtSpd, fmtDist, fmtTs, altLabel, spdLabel, distLabel } = useFormat();

  // Header (cols.map below) + body <TD> must be guarded by the same boolean.
  // When no row in the current result set has route data, drop the column
  // entirely rather than showing a column full of "—".
  const hasAnyRoute = (flights ?? []).some((f) => f.origin_icao || f.dest_icao);
  // Column only appears when the backend returned has_acars (VDL2 enabled).
  const hasAnyAcars = (flights ?? []).some((f) => f.has_acars !== undefined);

  const cols: ColDef[] = [
    { key: 'first_seen', label: 'First seen' },
    { key: 'duration_sec', label: 'Duration', hideOnMobile: true },
    { key: 'icao_hex', label: 'ICAO' },
    { key: 'callsign', label: 'Callsign' },
    { key: 'registration', label: 'Reg' },
    { key: 'aircraft_type', label: 'Type', hideOnMobile: true },
    ...(hasAnyRoute ? ([{ key: null, label: 'Route', hideOnMobile: true }] as ColDef[]) : []),
    ...(hasAnyAcars ? ([{ key: null, label: 'ACARS', hideOnMobile: true }] as ColDef[]) : []),
    { key: 'primary_source', label: 'Source', hideOnMobile: true },
    { key: 'max_alt_baro', label: altLabel(), hideOnMobile: true },
    { key: 'max_gs', label: spdLabel(), hideOnMobile: true },
    { key: 'max_distance_nm', label: distLabel(), hideOnMobile: true },
    { key: 'total_positions', label: 'Positions', hideOnMobile: true },
  ];

  function toggleSort(key: SortKey | null) {
    if (!key) return;
    if (sortBy === key) {
      onSortChange(key, sortDir === 'asc' ? 'desc' : 'asc');
    } else {
      // Default: descending for first_seen, alphabetical (asc) for textual cols.
      const defaultDir: SortDir =
        key === 'first_seen' ||
        key === 'duration_sec' ||
        key === 'max_alt_baro' ||
        key === 'max_gs' ||
        key === 'max_distance_nm' ||
        key === 'total_positions'
          ? 'desc'
          : 'asc';
      onSortChange(key, defaultDir);
    }
  }

  if (error) {
    return <Alert variant="error">Failed to load flights: {error.message}</Alert>;
  }

  if (isLoading && (!flights || flights.length === 0)) {
    return <Skeleton className="h-64 w-full" />;
  }

  if (flights && flights.length === 0) {
    return (
      <div
        className="py-8 text-center text-sm text-[var(--color-text-dim)]"
        data-testid="flights-empty"
      >
        No flights match the current filters.
      </div>
    );
  }

  return (
    <Table data-testid="flights-table">
      <THead>
        <TR>
          {cols.map((c) => {
            const label = c.label;
            const sortKey = c.key !== null && sortableKeys.includes(c.key) ? c.key : null;
            const isSortedHere = sortKey !== null && sortKey === sortBy;
            return (
              <TH
                key={label}
                className={cn(
                  c.hideOnMobile && 'hidden md:table-cell',
                  sortKey && 'cursor-pointer select-none',
                )}
                aria-sort={
                  sortKey === null
                    ? undefined
                    : !isSortedHere
                      ? 'none'
                      : sortDir === 'asc'
                        ? 'ascending'
                        : 'descending'
                }
              >
                {sortKey ? (
                  <button
                    type="button"
                    onClick={() => toggleSort(sortKey)}
                    className="flex items-center gap-1 font-medium uppercase tracking-wide hover:text-[var(--color-accent)]"
                    data-testid={`flights-sort-${sortKey}`}
                  >
                    {label}
                    {isSortedHere ? (
                      sortDir === 'asc' ? (
                        <ChevronUpIcon aria-hidden="true" />
                      ) : (
                        <ChevronDownIcon aria-hidden="true" />
                      )
                    ) : null}
                  </button>
                ) : (
                  label
                )}
              </TH>
            );
          })}
        </TR>
      </THead>
      <TBody>
        {(flights ?? []).map((f) => (
          <TR key={f.id} data-testid={`flights-row-${f.id}`}>
            {/* Stripe lives on the FIRST cell because <table> uses
                border-collapse (see Table.tsx) which suppresses tr-level
                borders. data-source attr is the test hook. */}
            <TD
              className="border-l-[3px] text-xs tabnum"
              style={{ borderLeftColor: stripeColor(f.primary_source) }}
              data-source={f.primary_source ?? ''}
              data-testid={`flights-row-${f.id}-stripe`}
            >
              <Link to={`/flight/${f.id}`} className="text-[var(--color-accent)] hover:underline">
                {fmtTs(f.first_seen)}
              </Link>
            </TD>
            <TD className="hidden md:table-cell tabnum">{fmtDur(f.duration_sec)}</TD>
            <TD className="font-mono">
              <Link
                to={`/aircraft/${f.icao_hex}`}
                className="text-[var(--color-accent)] hover:underline"
              >
                {f.icao_hex}
              </Link>
            </TD>
            <TD>{f.callsign ?? '—'}</TD>
            <TD>{f.registration ?? '—'}</TD>
            <TD className="hidden md:table-cell">
              <span className="inline-flex items-center gap-1.5">
                {f.aircraft_type ?? '—'}
                <FlagBadge flags={f.flags} />
              </span>
            </TD>
            {hasAnyRoute && (
              <TD className="hidden md:table-cell">
                {f.origin_icao || f.dest_icao ? (
                  <span className="font-mono text-xs tabnum">
                    {f.origin_icao ?? '???'}→{f.dest_icao ?? '???'}
                  </span>
                ) : (
                  '—'
                )}
              </TD>
            )}
            {hasAnyAcars && (
              <TD className="hidden md:table-cell" data-testid={`flights-row-${f.id}-acars`}>
                {f.has_acars ? <Badge variant="muted">acars</Badge> : '—'}
              </TD>
            )}
            <TD className="hidden md:table-cell">
              <SourceBadge source={f.primary_source} size="sm" />
            </TD>
            <TD className="hidden md:table-cell tabnum">{fmtAlt(f.max_alt_baro)}</TD>
            <TD className="hidden md:table-cell tabnum">{fmtSpd(f.max_gs)}</TD>
            <TD className="hidden md:table-cell tabnum">{fmtDist(f.max_distance_nm)}</TD>
            <TD className="hidden md:table-cell tabnum">{f.total_positions.toLocaleString()}</TD>
          </TR>
        ))}
      </TBody>
    </Table>
  );
}
