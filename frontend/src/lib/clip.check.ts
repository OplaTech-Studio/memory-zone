// Run: node --experimental-strip-types src/lib/clip.check.ts
import assert from "node:assert/strict";
import { clip } from "./clip.ts";

assert.equal(clip("Hà Nội", 32), "Hà Nội");
assert.equal(clip("abcdef", 4), "abc…");
assert.equal(clip("ab\u{1F680}cd", 4), "ab…", "half an emoji");
const family = "\u{1F468}\u200d\u{1F469}\u200d\u{1F467}";
const flag = "\u{1F1FB}\u{1F1F3}";
for (let max = 1; max <= family.length; max++) assert.equal(clip(`${family}!`, max), "…", "a part of a family");
assert.equal(clip(`${family}!!`, family.length + 1), `${family}…`);
for (const max of [2, 3, 4]) assert.equal(clip(`a${flag}!!`, max), "a…", "half a flag");
const apart = "Hà Nội là thủ đô".normalize("NFD");
for (let max = 2; max < apart.length; max++) {
  const kept = clip(apart, max).slice(0, -1);
  assert.ok("Hà Nội là thủ đô".startsWith(kept.normalize("NFC")), `a letter lost its accent: ${kept}`);
}
console.log("ok: a text is cut between letters");
