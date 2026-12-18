/**
 * Latest-request-wins for a view that refetches on every click (see latestRequest.check.ts).
 *
 * The code graph takes seconds to build on a large checkout. Without this, each mode switch,
 * filter or node click starts another request and lets every older one finish: responses land
 * in whatever order the server returns them, each replaces the graph and restarts its layout,
 * and the last one to arrive (not the last one asked for) is what stays on screen. Chrome also
 * serializes identical GETs behind its HTTP cache lock, so a third click on the same mode waits
 * for both earlier copies before it even starts.
 *
 * `start()` aborts the previous request and returns the signal for the new one. Pass it to
 * fetch, and after every await drop the result if `signal.aborted` — a response can resolve
 * between the abort and the check, which is why aborting alone is not enough.
 */
export interface LatestRequest {
  start(): AbortSignal;
  cancel(): void;
}

export function latestRequest(): LatestRequest {
  let current: AbortController | null = null;
  return {
    start() {
      current?.abort();
      current = new AbortController();
      return current.signal;
    },
    cancel() {
      current?.abort();
      current = null;
    },
  };
}

/** True for the error fetch throws when its signal is aborted; that is not a failure to show. */
export function isAbortError(err: unknown): boolean {
  return err instanceof DOMException && err.name === "AbortError";
}
