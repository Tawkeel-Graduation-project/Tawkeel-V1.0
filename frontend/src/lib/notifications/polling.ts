import { getErrorKind } from "@/lib/errors";
import { NotificationsError } from "./api";

/** As the backend asks (docs/notifications.md): 4 calls a minute, the limit is 20. */
export const POLL_INTERVAL_MS = 15_000;

export interface UnreadPolling {
  stop: () => void;
  /** The tab became visible: ask now if the last call is old enough. */
  wake: () => void;
  /** Wrap a mark-as-read call: a count read before it is saved is out of date. */
  whileMarking: <T>(work: Promise<T>) => Promise<T>;
}

/**
 * Keep the unread count fresh. Two calls are never closer than the interval,
 * whatever wakes it, so switching tabs can't use up the rate limit. A failure
 * keeps the last count and tries again; an ended session stops it.
 */
export function startUnreadPolling({
  fetchCount,
  onCount,
  isVisible,
}: {
  fetchCount: () => Promise<number>;
  onCount: (unread: number) => void;
  isVisible: () => boolean;
}): UnreadPolling {
  let timer: ReturnType<typeof setTimeout> | undefined;
  let stopped = false;
  let inFlight = false;
  // Not Date.now(): correcting the computer's clock must not stretch the wait.
  let nextAt = performance.now();
  let version = 0;
  let marking = 0;

  function schedule() {
    clearTimeout(timer);
    if (!stopped && !inFlight) timer = setTimeout(() => void tick(), Math.max(0, nextAt - performance.now()));
  }

  async function tick() {
    // Hidden: no timer is left running; wake() starts it again.
    if (stopped || inFlight || !isVisible()) return;
    inFlight = true;
    nextAt = performance.now() + POLL_INTERVAL_MS;
    const asked = version;
    try {
      const unread = await fetchCount();
      if (!stopped && asked === version && marking === 0) onCount(unread);
    } catch (err) {
      if (getErrorKind(err) === "unauthorized") stopped = true;
      if (err instanceof NotificationsError && err.retryAfter) {
        nextAt = Math.max(nextAt, performance.now() + err.retryAfter * 1000);
      }
    }
    inFlight = false;
    schedule();
  }

  schedule();
  return {
    stop() {
      stopped = true;
      clearTimeout(timer);
    },
    wake: schedule,
    async whileMarking(work) {
      version += 1;
      marking += 1;
      try {
        return await work;
      } finally {
        version += 1;
        marking -= 1;
      }
    },
  };
}
