import type { UseQueryResult } from '@tanstack/react-query';
import { Alert } from '@/components/ui/Alert';
import { Button } from '@/components/ui/Button';
import { errMsg } from '@/lib/errMsg';
import { isBusy } from '@/lib/heavyQuery';

interface Props {
  q: Pick<UseQueryResult, 'isError' | 'error' | 'isFetching' | 'failureReason' | 'refetch'>;
}

/** "Still computing" / "failed" state of a query that uses `heavyQueryRetry`. */
export function HeavyQueryNotice({ q }: Props) {
  if (q.isFetching && isBusy(q.failureReason)) {
    return (
      <Alert variant="info" role="status" data-testid="still-computing">
        The server is still computing this view. The page updates by itself.
      </Alert>
    );
  }
  if (q.isError && !q.isFetching) {
    return (
      <Alert
        variant="error"
        className="flex flex-wrap items-center justify-between gap-2"
        data-testid="load-failed"
      >
        <span>Failed to load: {errMsg(q.error)}</span>
        <Button variant="secondary" size="sm" onClick={() => q.refetch()}>
          Try again
        </Button>
      </Alert>
    );
  }
  return null;
}
