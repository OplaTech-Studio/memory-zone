// Self-check: node --experimental-strip-types src/lib/formatDate.check.ts
//
// The API sends some dates with a time zone and some without. Both mean UTC, and one read as
// local time is off by hours.
import assert from "node:assert";
import { formatDate } from "./formatDate.ts";

assert.match(formatDate("2026-12-28T14:05:00"), /^2[789] Dec 2026, \d\d:\d5$/);
assert.equal(formatDate("2026-12-28T14:05:00.123456"), formatDate("2026-12-28T14:05:00+00:00"));
assert.equal(formatDate("2026-12-28T14:05:00Z"), formatDate("2026-12-28T14:05:00"));
for (const none of [null, undefined, "", "nonsense"]) assert.equal(formatDate(none), "");

console.log("formatDate.check.ts OK");
