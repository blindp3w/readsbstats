import type { ReactNode } from 'react';
import { cn } from '@/lib/cn';

// Holds the results of a filtered query. While `updating`, they still belong to
// the previous filter: dimmed (after a moment, so a quick answer does not
// flicker) and marked busy. The page's header says "Updating…" as well.
export function Results({
  updating,
  children,
  ...rest
}: {
  updating: boolean;
  children: ReactNode;
  'data-testid'?: string;
}) {
  return (
    <div
      aria-busy={updating}
      className={cn(
        'space-y-4 transition-opacity duration-150',
        updating && 'opacity-50 delay-150',
      )}
      {...rest}
    >
      {children}
    </div>
  );
}
