// Self-check: node --experimental-strip-types src/lib/communityRebuild.check.ts
//
// Pins what the person reads for every answer the job endpoint can give, that no text written
// for programs gets through, and that the page stops looking in the end. The states and error
// texts below are the ones app/worker.py and app/routes/memory.py write.
import assert from "node:assert";
import { describeRebuild, describeRefusal, describeResult, lookPause, type Rebuild } from "./communityRebuild.ts";

const MINUTE = 60_000;
const seen: Rebuild[] = [];
const look = (state: string, error: string | null = null, waitedMs = 0) => {
  const rebuild = describeRebuild({ state, error }, waitedMs, 0);
  seen.push(rebuild);
  return rebuild;
};

// Going on: each state of the job has words of its own.
for (const [state, words] of [
  ["pending", /Waiting for the server/],
  ["running", /Grouping/],
  ["retrying", /tries again by itself/],
  ["waiting for quota", /usage limit/],
  ["waiting for the model", /cannot be reached/],
] as const) {
  const { phase, text } = look(state, state === "retrying" ? "ValueError: x" : null);
  assert.equal(phase, "working", state);
  assert.match(text, words);
}
assert.match(look("running", null, 11 * MINUTE).text, /Still grouping/);

// Done: with how many, and "nothing to group" is not a failure.
assert.equal(look("done").phase, "done");
assert.equal(describeResult(12).text, "Done. 12 communities found.");
assert.equal(describeResult(1).text, "Done. 1 community found.");
assert.deepEqual([describeResult(0).phase, /nothing to group/.test(describeResult(0).text)], ["done", true]);
assert.match(describeResult(null).text, /could not be loaded/);

// Failed: the reason in words a person can act on.
for (const [error, words] of [
  ["timed out after 1800s", /longer than the server allows/],
  ["APIConnectionError: Connection error.", /could not reach its AI model/],
  ["RateLimitError: Rate limit exceeded (caused by RateLimitError: Error code: 429)", /usage limit/],
  ["AuthenticationError: Error code: 401 - {'error': 'bad key'}", /did not accept the key/],
  ["community rebuilds are disabled (COMMUNITIES_ENABLED=false)", /switched off/],
  ["dropped: project memory was flushed at 2026-01-01T00:00:00, after this was queued", /was cleared/],
  ["ServiceUnavailable: Couldn't connect to localhost:7687", /Something went wrong on the server/],
  [null, /Something went wrong on the server/],
] as const) {
  const { phase, text } = look("failed", error);
  assert.equal(phase, "failed");
  assert.match(text, words);
}
assert.equal(describeRebuild("gone", 0, 0).phase, "failed");

// Refused: only the server's own 503 means "switched off", not the one of a proxy before it.
const DISABLED = "Community rebuilds are disabled (COMMUNITIES_ENABLED=false). A rebuild currently stalls…";
assert.match(describeRefusal(503, DISABLED).text, /switched off/);
assert.match(describeRefusal(503, undefined).text, /Could not start/);
assert.match(describeRefusal(500, "internal error").text, /Could not start/);
seen.push(describeRefusal(503, DISABLED), describeRefusal(500, "internal error"));

// The page stops looking: after ten looks without an answer, and after an hour, unless the
// answer to the last look is that the job is over.
assert.equal(describeRebuild(null, 0, 9).phase, "working");
assert.equal(describeRebuild(null, 0, 10).phase, "lost");
assert.equal(look("waiting for quota", null, 60 * MINUTE).phase, "lost");
assert.equal(look("done", null, 60 * MINUTE).phase, "done");
let looks = 0;
for (let waited = 0; describeRebuild({ state: "running", error: null }, waited, 0).phase === "working"; looks++) {
  waited += lookPause(waited);
}
assert.ok(looks < 300, `an hour of waiting costs ${looks} requests`);

// No endpoint, setting, exception name or status code reaches the page.
for (const { text } of seen) {
  assert.doesNotMatch(text, /GET |POST |\/|[A-Z]+_[A-Z]+|Error\b|\b[45]\d\d\b|uuid|null|undefined|!/, text);
}

console.log("communityRebuild: ok");
