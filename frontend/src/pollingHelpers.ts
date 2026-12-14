import type { DownloadRequest } from "./components/Types";

export function isActiveRequest(request: Pick<DownloadRequest, "status">): boolean {
  return request.status === "pending" || request.status === "queued" || request.status === "retrying";
}

/**
 * Pick which stored requests should be queried during a status refresh.
 *
 * Periodic polling only checks active downloads so completed/failed history
 * cards do not generate repeated status requests. Full refreshes (page load /
 * socket reconnect) still verify every card once.
 */
export function selectRequestsToPoll(
  requests: DownloadRequest[],
  onlyActive: boolean
): DownloadRequest[] {
  return onlyActive ? requests.filter(isActiveRequest) : requests;
}

export type ThrottledPersister<T> = {
  schedule: (value: T) => void;
  writeNow: (value: T) => void;
  flush: () => void;
  cancel: () => void;
};

/**
 * Throttle high-frequency localStorage writes (e.g. progress events) while
 * allowing structural state changes to flush immediately.
 */
export function createThrottledPersister<T>(
  write: (value: T) => void,
  delayMs: number = 1500,
  timers: {
    setTimeout: (fn: () => void, ms: number) => ReturnType<typeof setTimeout>;
    clearTimeout: (id: ReturnType<typeof setTimeout>) => void;
  } = {
    setTimeout: (fn, ms) => globalThis.setTimeout(fn, ms),
    clearTimeout: (id) => globalThis.clearTimeout(id),
  }
): ThrottledPersister<T> {
  let pending: { value: T } | null = null;
  let timer: ReturnType<typeof setTimeout> | null = null;

  const clearTimer = () => {
    if (timer !== null) {
      timers.clearTimeout(timer);
      timer = null;
    }
  };

  const flush = () => {
    clearTimer();
    if (pending !== null) {
      const value = pending.value;
      pending = null;
      write(value);
    }
  };

  return {
    schedule(value: T) {
      pending = { value };
      if (timer === null) {
        timer = timers.setTimeout(flush, delayMs);
      }
    },
    writeNow(value: T) {
      clearTimer();
      pending = null;
      write(value);
    },
    flush,
    cancel() {
      clearTimer();
      pending = null;
    },
  };
}
