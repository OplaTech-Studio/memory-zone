// Self-check: node --experimental-strip-types src/lib/formatDate.check.ts
//
// The API sends some dates with a time zone and some without. Both mean UTC, and one read as
// local time is off by hours.
import assert from "node:assert";
import { dayBounds, formatDate } from "./formatDate.ts";

assert.match(formatDate("2026-12-28T14:05:00"), /^2[789] Dec 2026, \d\d:\d[05]$/);
assert.equal(formatDate("2026-12-28T14:05:00.123456"), formatDate("2026-12-28T14:05:00+00:00"));
assert.equal(formatDate("2026-12-28T14:05:00Z"), formatDate("2026-12-28T14:05:00"));
for (const none of [null, undefined, "", "nonsense"]) assert.equal(formatDate(none), "");

const { start_date, end_date } = dayBounds("2026-03-01", "2026-03-08");
assert.equal(new Date(start_date!).getTime(), new Date(2026, 2, 1).getTime(), "the first day begins here");
assert.ok(new Date(end_date!).getTime() < new Date(2026, 2, 8).getTime(), "the last day is not in it");
assert.deepEqual(dayBounds("", ""), { start_date: null, end_date: null });

console.log("formatDate.check.ts OK");
