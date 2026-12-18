// Self-check: node --experimental-strip-types src/lib/latestRequest.check.ts
//
// Pins latest-request-wins: starting a request aborts the one before it, cancel() aborts the
// one in flight (unmount), and an abort is recognised as such rather than shown as an error.
// Breaking any of these brings back overlapping graph loads whose stale responses overwrite
// the mode the user picked last.
import assert from "node:assert";
import { isAbortError, latestRequest } from "./latestRequest.ts";

const req = latestRequest();
const first = req.start();
assert.equal(first.aborted, false);

const second = req.start();
assert.equal(first.aborted, true, "a new request must abort the previous one");
assert.equal(second.aborted, false);

req.cancel();
assert.equal(second.aborted, true, "cancel() must abort the request in flight");
req.cancel(); // idempotent once nothing is in flight

const third = req.start();
assert.equal(third.aborted, false, "start() after cancel() begins a fresh request");

// Out-of-order completion: the older response resolves last, and must be dropped.
{
  const r = latestRequest();
  const shown: string[] = [];
  const load = (name: string, ms: number) => {
    const signal = r.start();
    return new Promise<void>((done) =>
      setTimeout(() => {
        if (!signal.aborted) shown.push(name);
        done();
      }, ms),
    );
  };
  await Promise.all([load("symbols (slow, asked first)", 30), load("files (fast, asked last)", 5)]);
  assert.deepEqual(shown, ["files (fast, asked last)"]);
}

// fetch rejects with an AbortError DOMException once its signal is aborted.
{
  const ctl = new AbortController();
  ctl.abort();
  const err = await fetch("http://127.0.0.1:9/", { signal: ctl.signal }).catch((e: unknown) => e);
  assert.equal(isAbortError(err), true);
  assert.equal(isAbortError(new Error("network down")), false);
}

console.log("latestRequest: ok");
