// Self-check: node --experimental-strip-types src/lib/graphNames.check.ts
//
// Names that lie on each other cannot be read. Pins that the more important one stays, and that a
// name which was left out takes no room from the next.
import assert from "node:assert";
import { onScreen, whichFit } from "./graphNames.ts";

/** A name of 20 by 10 around (x, y). */
const at = (x: number, y: number) => ({ left: x - 10, top: y - 5, right: x + 10, bottom: y + 5 });

assert.deepEqual(whichFit([], 9), []);
assert.deepEqual(whichFit([at(0, 0), at(5, 0)], 9), [true, false], "the first one is the one that stays");
assert.deepEqual(whichFit([at(0, 0), at(20, 0), at(0, 10)], 9), [true, true, true], "side by side is not on each other");
assert.deepEqual(whichFit([at(0, 0), at(15, 0), at(30, 0)], 9), [true, false, true], "what is left out takes no room");
assert.deepEqual(whichFit([at(0, 0), at(15, 8)], 9), [true, false], "a corner is enough");
assert.deepEqual(whichFit([at(0, 0), at(5, 0), at(30, 0), at(60, 0)], 2), [true, false, true, false], "the first two that fit");

// A camera at (0, 0, 100) that looks at the origin, with an angle of 90 degrees and a view of 200 by 100.
const camera = {
  matrixWorldInverse: { elements: [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, -100, 1] },
  projectionMatrix: { elements: [0.5, 0, 0, 0, 0, 1, 0, 0, 0, 0, -1, -1, 0, 0, -1, 0] },
};
assert.deepEqual(onScreen(camera, 200, 100, 0, 0, 0), { x: 100, y: 50, unit: 0.5 });
assert.deepEqual(onScreen(camera, 200, 100, 200, 100, 0), { x: 200, y: 0, unit: 0.5 }, "the upper right corner");
assert.deepEqual(onScreen(camera, 200, 100, 0, 0, 50), { x: 100, y: 50, unit: 1 }, "half as far is twice as large");
assert.equal(onScreen(camera, 200, 100, 0, 0, 101), null, "behind the camera");

console.log("graphNames.check.ts OK");
