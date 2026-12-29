// Self-check: node --experimental-strip-types src/lib/graphNames.check.ts
//
// Names that lie on each other cannot be read. Pins that the more important one stays, and that a
// name which was left out takes no room from the next.
import assert from "node:assert";
import { whichFit } from "./graphNames.ts";

/** A name of 20 by 10 around (x, y). */
const at = (x: number, y: number) => ({ left: x - 10, top: y - 5, right: x + 10, bottom: y + 5 });

assert.deepEqual(whichFit([], 9), []);
assert.deepEqual(whichFit([at(0, 0), at(5, 0)], 9), [true, false], "the first one is the one that stays");
assert.deepEqual(whichFit([at(0, 0), at(20, 0), at(0, 10)], 9), [true, true, true], "side by side is not on each other");
assert.deepEqual(whichFit([at(0, 0), at(15, 0), at(30, 0)], 9), [true, false, true], "what is left out takes no room");
assert.deepEqual(whichFit([at(0, 0), at(15, 8)], 9), [true, false], "a corner is enough");
assert.deepEqual(whichFit([at(0, 0), at(5, 0), at(30, 0), at(60, 0)], 2), [true, false, true, false], "the first two that fit");

console.log("graphNames.check.ts OK");
