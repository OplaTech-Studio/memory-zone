// Run: node --experimental-strip-types src/lib/clip.check.ts
import assert from "node:assert/strict";
import { clip } from "./clip.ts";

assert.equal(clip("Hà Nội", 32), "Hà Nội");
assert.equal(clip("abcdef", 4), "abc…");
assert.equal(clip("ab\u{1F680}cd", 4), "ab…", "half an emoji");
const apart = "Hà Nội là thủ đô".normalize("NFD");
for (let max = 2; max < apart.length; max++) {
  const kept = clip(apart, max).slice(0, -1);
  assert.ok("Hà Nội là thủ đô".startsWith(kept.normalize("NFC")), `a letter lost its accent: ${kept}`);
}
console.log("ok: a text is cut between letters");
