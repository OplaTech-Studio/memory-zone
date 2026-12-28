// Self-check: node --experimental-strip-types src/lib/factDates.check.ts
//
// Pins when the dashboard calls a fact "no longer true". Reading only one of the two dates, or
// taking a planned end for a past one, shows a wrong fact as right or a right one as wrong.
import assert from "node:assert";
import { endedAt } from "./factDates.ts";

const now = Date.parse("2026-12-28T12:00:00Z");
const past = "2026-12-27T09:12:00+00:00";
const future = "2027-01-31T00:00:00+00:00";

assert.equal(endedAt({}, now), null);
assert.equal(endedAt({ invalid_at: null, expired_at: null }, now), null);
assert.equal(endedAt({ invalid_at: past, expired_at: null }, now), past);
assert.equal(endedAt({ invalid_at: null, expired_at: past }, now), past);
assert.equal(endedAt({ invalid_at: future }, now), null, "an end that has not come yet");
assert.equal(endedAt({ invalid_at: future, expired_at: past }, now), past);

console.log("factDates.check.ts OK");
