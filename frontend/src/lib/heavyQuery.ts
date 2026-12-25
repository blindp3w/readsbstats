// Stats and Gallery: a cold answer can take a while on the Pi. The API then
// answers 503 while other views are computed, and the page keeps asking. 504
// (this view takes too long) counts as a failure. See api/_deps.py
// heavy_request().
import { ApiError } from '@/lib/api';

const BUSY_RETRIES = 12;
const BUSY_DELAY_MS = 5_000;

export const isBusy = (e: unknown): boolean => e instanceof ApiError && e.status === 503;

export const heavyQueryRetry = {
  retry: (failures: number, e: Error) => failures < (isBusy(e) ? BUSY_RETRIES : 1),
  retryDelay: (_failures: number, e: Error) => (isBusy(e) ? BUSY_DELAY_MS : 1_000),
};
