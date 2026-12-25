import { useEffect, useRef, useState } from 'react';
import { useInfiniteQuery, useQuery } from '@tanstack/react-query';
import { apiJson } from '@/lib/api';
import { errMsg } from '@/lib/errMsg';
import { useSearchParam, useSearchParamBatch } from '@/hooks/useSearchParam';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/Card';
import { Input } from '@/components/ui/Input';
import { Label } from '@/components/ui/Label';
import { Button } from '@/components/ui/Button';
import { Badge } from '@/components/ui/Badge';
import { Skeleton } from '@/components/ui/Skeleton';
import { Alert } from '@/components/ui/Alert';
import { PageSkeleton } from '@/components/PageSkeleton';
import { MessageList } from '@/components/vdl2/MessageList';
import { useVdl2Health } from '@/hooks/useVdl2Enabled';
import { useAcarsDecoder, useAcarsDecoderStatus } from '@/hooks/useAcarsDecoder';
import { useDebouncedValue } from '@/hooks/useDebouncedValue';
import { labelName } from '@/lib/vdl2Labels';
import type { Settings, Vdl2MessagesResponse, Vdl2StatsSummary } from '@/lib/types';

// VDL2 / ACARS message feed (opt-in feature; the nav item + this page only
// appear when RSBS_VDL2_ENABLED). Data comes from the SEPARATE vdl2.db via
// /api/vdl2/*. Message bodies are untrusted upstream text — always rendered as
// plain React text children, which React escapes automatically (no raw HTML).

const PAGE = 100;

export default function Vdl2Page() {
  const settingsQ = useQuery({
    queryKey: ['settings'],
    queryFn: () => apiJson<Settings>('settings'),
    staleTime: 60_000,
  });
  const enabled = settingsQ.data?.vdl2_enabled === true;
  const {
    available,
    isLoading: healthLoading,
    isError: healthError,
  } = useVdl2Health({
    recheckMs: enabled ? 30_000 : undefined,
  });
  // Only hit /api/vdl2/* once the DB is known to be reachable: while health is
  // loading (or says unavailable / failed) `available` is false, so the feed and
  // stats don't poll endpoints that would just error every 15 s.
  const active = enabled && available;

  // Filters live in the URL so the view is shareable + back-button friendly.
  const [q, setQ] = useSearchParam('q', '');
  const [label, setLabel] = useSearchParam('label', '');
  const [reg, setReg] = useSearchParam('reg', '');
  const [hex, setHex] = useSearchParam('hex', '');
  // Show intermediate blocks of reassembled multi-block messages (hidden by default).
  const [frag, setFrag] = useSearchParam('frag', '');
  const showFragments = frag === '1';
  // Client-side only: hide rows the decoder can't decode (no API param).
  const [decodedParam, setDecodedParam] = useSearchParam('dec', '');
  const decodedOnly = decodedParam === '1';
  // The registration box writes the URL on every keystroke (responsive input),
  // but the backend scans per request — so the feed query follows a debounced copy.
  const debouncedReg = useDebouncedValue(reg, 300);

  const updateFilters = useSearchParamBatch();

  // Debounce the search box into the `q` URL param (one update per pause).
  const [qInput, setQInput] = useState(q);
  useEffect(() => {
    const t = setTimeout(() => setQ(qInput.trim()), 300);
    return () => clearTimeout(t);
  }, [qInput, setQ]);
  // Keep the box in sync when `q` changes externally (back/forward). Adjust
  // during render (React's "you might not need an effect" pattern) rather than
  // in a useEffect — react-hooks/set-state-in-effect is an error under the
  // strict lint config. We only act when the last-seen `q` actually changes, so
  // this can't loop. Our own debounce writes `qInput.trim()` to the URL; that
  // echo must NOT be copied back, or it eats the trailing space the user just
  // typed ("gate " -> "gate", then the next key gives "gate12").
  const [prevQ, setPrevQ] = useState(q);
  if (q !== prevQ) {
    setPrevQ(q);
    if (q !== qInput.trim()) setQInput(q);
  }

  // True while the feed viewport is scrolled away from the top. Live polling
  // pauses then: a refetch prepends new rows and would make the content jump
  // under a reading user. MessageList reports 0 again on unmount.
  const [scrolled, setScrolled] = useState(false);
  const feedViewport = useRef<HTMLDivElement>(null);
  const decoderStatus = useAcarsDecoderStatus();
  // Shared, stable decode fn (per-message-id cache) — also handed to MessageList so
  // the filter and the rendering agree and nothing is decoded twice.
  const decode = useAcarsDecoder();

  const feed = useInfiniteQuery({
    queryKey: ['vdl2-messages', { q, label, reg: debouncedReg, hex, showFragments }],
    enabled: active,
    initialPageParam: undefined as number | undefined,
    queryFn: ({ pageParam }) => {
      const p = new URLSearchParams({ limit: String(PAGE) });
      if (pageParam) p.set('before_id', String(pageParam));
      if (q) p.set('q', q);
      if (label) p.set('label', label);
      if (debouncedReg) p.set('reg', debouncedReg);
      if (hex) p.set('hex', hex);
      if (showFragments) p.set('fragments', 'true');
      return apiJson<Vdl2MessagesResponse>('vdl2/messages?' + p.toString());
    },
    getNextPageParam: (last) => last.next_before_id ?? undefined,
    // Live-refresh only the initial page; once the user pages into history
    // (more than one page loaded) or scrolls down, stop polling so we don't
    // refetch everything / shift the rows under the reader.
    refetchInterval: (query) =>
      scrolled || (query.state.data?.pages.length ?? 0) > 1 ? false : 15_000,
    staleTime: 5_000,
  });

  const stats = useQuery({
    // Own key: the Stats-page card caches the FULL payload under ['vdl2-stats'].
    queryKey: ['vdl2-stats-summary'],
    queryFn: () => apiJson<Vdl2StatsSummary>('vdl2/stats?summary=true'),
    enabled: active,
    refetchInterval: 15_000,
    staleTime: 5_000,
  });

  // Show the skeleton while settings load AND while the health bit is still
  // resolving for an enabled feature — otherwise `available` is briefly false
  // and the page flashes the "unavailable" notice before the first /api/health
  // response lands.
  if (settingsQ.isLoading || (enabled && healthLoading)) {
    return <PageSkeleton />;
  }
  if (settingsQ.isError) {
    return (
      <div className="mx-auto max-w-5xl px-4 py-6" data-testid="page-vdl2">
        <Alert variant="error">Failed to load runtime settings: {errMsg(settingsQ.error)}</Alert>
      </div>
    );
  }
  if (!enabled) {
    return (
      <div className="mx-auto max-w-5xl px-4 py-6" data-testid="page-vdl2">
        <Alert variant="info" data-testid="vdl2-disabled">
          The VDL2 / ACARS feature is disabled. Set <code>RSBS_VDL2_ENABLED=true</code> on the web
          and ingest services to enable it.
        </Alert>
      </div>
    );
  }
  if (healthError && !available) {
    // /api/health itself failed — we don't know whether the DB is reachable.
    return (
      <div className="mx-auto max-w-5xl px-4 py-6" data-testid="page-vdl2">
        <Alert variant="warn" data-testid="vdl2-status-error">
          Couldn’t load the VDL2 status (health check failed). Trying again every 30 seconds.
        </Alert>
      </div>
    );
  }
  if (!available) {
    return (
      <div className="mx-auto max-w-5xl px-4 py-6" data-testid="page-vdl2">
        <Alert variant="warn" data-testid="vdl2-unavailable">
          VDL2 is enabled but its database isn’t reachable yet (no messages stored, or the ingest
          service hasn’t started). The feed will appear once data is available.
        </Alert>
      </div>
    );
  }

  const messages = feed.data?.pages.flatMap((p) => p.messages) ?? [];
  const hasActiveFilter = Boolean(q || label || reg || hex || showFragments || decodedOnly);
  const decodedCount = messages.reduce((n, m) => (m.body && decode(m) ? n + 1 : n), 0);
  const visibleMessages = decodedOnly ? messages.filter((m) => m.body && decode(m)) : messages;

  function resumeLive() {
    if (feedViewport.current) feedViewport.current.scrollTop = 0;
    setScrolled(false);
    void feed.refetch();
  }

  function clearFilters() {
    // One atomic update — React Router v7 drops all but the last of N
    // back-to-back setSearchParams calls in a single handler (see
    // useSearchParam.ts). The qInput box is cleared explicitly below, and also
    // re-syncs on `q` via the render-phase check next to the debounce.
    setQInput('');
    updateFilters({ q: null, label: null, reg: null, hex: null, frag: null, dec: null });
  }

  return (
    <div className="mx-auto max-w-5xl space-y-4 px-4 py-6" data-testid="page-vdl2">
      <header className="space-y-1">
        <h1 className="text-xl font-semibold">VDL2 / ACARS Messages</h1>
        <p className="text-sm text-[var(--color-text-dim)]">
          Live VHF Data Link Mode 2 traffic decoded by the receiver. Stored separately from flight
          history.
        </p>
      </header>

      {/* Stats */}
      <div className="flex flex-wrap gap-2" data-testid="vdl2-stats">
        <Badge variant="muted" data-testid="vdl2-stat-total">
          {stats.data ? stats.data.total.toLocaleString() : '—'} total
        </Badge>
        <Badge variant="muted">
          {stats.data ? stats.data.last_hour.toLocaleString() : '—'} last hour
        </Badge>
        <Badge variant="muted">
          {stats.data ? stats.data.aircraft.toLocaleString() : '—'} aircraft
        </Badge>
        {stats.isError && !stats.data && (
          <span
            className="self-center text-xs text-[var(--color-text-dim)]"
            data-testid="vdl2-stats-error"
          >
            Stats unavailable
          </span>
        )}
      </div>

      {/* Filters */}
      <Card data-testid="vdl2-filters-card">
        <CardContent className="pt-3 pb-3">
          <div className="flex flex-wrap items-end gap-2 md:flex-nowrap">
            <div className="min-w-[200px] flex-1">
              <Label htmlFor="vdl2-search">Search text</Label>
              <Input
                id="vdl2-search"
                type="text"
                value={qInput}
                onChange={(e) => setQInput(e.target.value)}
                placeholder="e.g. EPWA, gate, callsign…"
                autoComplete="off"
                spellCheck={false}
                data-testid="vdl2-search"
              />
            </div>
            <div className="relative w-[120px] shrink-0">
              <Label htmlFor="vdl2-label">Label</Label>
              <Input
                id="vdl2-label"
                type="text"
                value={label}
                onChange={(e) => setLabel(e.target.value.trim())}
                placeholder="H1"
                autoComplete="off"
                spellCheck={false}
                data-testid="vdl2-label"
              />
              {labelName(label) && (
                <p
                  className="absolute left-0 top-full mt-0.5 max-w-[150px] truncate text-[10px] leading-tight text-[var(--color-text-dim)]"
                  data-testid="vdl2-label-name"
                >
                  {labelName(label)}
                </p>
              )}
            </div>
            <div className="w-[150px] shrink-0">
              <Label htmlFor="vdl2-reg">Registration</Label>
              <Input
                id="vdl2-reg"
                type="text"
                value={reg}
                onChange={(e) => setReg(e.target.value.trim())}
                placeholder="SP-"
                autoComplete="off"
                spellCheck={false}
                data-testid="vdl2-reg"
              />
            </div>
            <label
              htmlFor="vdl2-frag"
              className="flex shrink-0 cursor-pointer items-center gap-1.5 self-end pb-2 text-sm"
            >
              <input
                id="vdl2-frag"
                type="checkbox"
                checked={showFragments}
                onChange={(e) => setFrag(e.target.checked ? '1' : '')}
                data-testid="vdl2-frag"
              />
              Show partial blocks
            </label>
            <label
              htmlFor="vdl2-decoded-only"
              className="flex shrink-0 cursor-pointer items-center gap-1.5 self-end pb-2 text-sm"
            >
              <input
                id="vdl2-decoded-only"
                type="checkbox"
                checked={decodedOnly}
                onChange={(e) => setDecodedParam(e.target.checked ? '1' : '')}
                data-testid="vdl2-decoded-only"
              />
              Decoded only
            </label>
            {hex && (
              <Badge variant="default" data-testid="vdl2-hex-chip">
                hex: {hex}
              </Badge>
            )}
            {hasActiveFilter && (
              <Button
                variant="secondary"
                size="field"
                onClick={clearFilters}
                data-testid="vdl2-clear"
                className="shrink-0 self-end"
              >
                Clear
              </Button>
            )}
          </div>
        </CardContent>
      </Card>

      {/* Feed */}
      <Card data-testid="vdl2-feed-card">
        <CardHeader>
          <CardTitle>Messages</CardTitle>
        </CardHeader>
        <CardContent>
          {feed.isError && <Alert variant="error">Failed to load: {errMsg(feed.error)}</Alert>}
          {feed.isLoading && <Skeleton className="h-40 w-full" />}
          {feed.isSuccess && messages.length === 0 && (
            <p
              className="py-6 text-center text-sm text-[var(--color-text-dim)]"
              data-testid="vdl2-empty"
            >
              No messages{hasActiveFilter ? ' match the current filters' : ' received yet'}.
            </p>
          )}
          {feed.isSuccess && messages.length > 0 && (
            <p className="mb-2 text-xs text-[var(--color-text-dim)]" data-testid="vdl2-decode-rate">
              Decoded {decodedCount.toLocaleString()} of {messages.length.toLocaleString()} loaded (
              {Math.round((decodedCount / messages.length) * 100)}%)
              {decodedOnly && ' — showing decoded only'}
            </p>
          )}
          {feed.isSuccess && messages.length > 0 && visibleMessages.length === 0 && (
            <p
              className="py-6 text-center text-sm text-[var(--color-text-dim)]"
              data-testid="vdl2-none-decoded"
            >
              None of the {messages.length.toLocaleString()} loaded messages could be decoded.
              {feed.hasNextPage && ' Load older messages or turn off "Decoded only".'}
            </p>
          )}
          {decoderStatus === 'unavailable' && (
            <p
              className="mb-2 text-xs text-[var(--color-text-dim)]"
              role="status"
              data-testid="vdl2-decoder-unavailable"
            >
              Decoder failed to load — reload the page to decode messages.
            </p>
          )}
          {visibleMessages.length > 0 && (
            <div className="relative">
              {scrolled && (
                <button
                  type="button"
                  className="absolute left-1/2 top-2 z-10 -translate-x-1/2 rounded-full border border-[var(--color-border-default)] bg-[var(--color-surface-2)] px-3 py-1 text-xs text-[var(--color-accent)] shadow-md hover:underline"
                  onClick={resumeLive}
                  data-testid="vdl2-resume-live"
                >
                  Live updates paused — scroll to top / click to resume
                </button>
              )}
              <MessageList
                messages={visibleMessages}
                decode={decode}
                onHexClick={setHex}
                onRegClick={setReg}
                onScrollTopChange={(top) => setScrolled(top > 0)}
                viewportRef={feedViewport}
                scrollTestId="vdl2-feed-scroll"
              />
            </div>
          )}
          {feed.hasNextPage && (
            <div className="mt-3 text-center">
              <Button
                variant="secondary"
                size="sm"
                onClick={() => feed.fetchNextPage()}
                disabled={feed.isFetchingNextPage}
                data-testid="vdl2-load-older"
              >
                {feed.isFetchingNextPage ? 'Loading…' : 'Load older'}
              </Button>
            </div>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
