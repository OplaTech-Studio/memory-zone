// Self-check: node --experimental-strip-types src/lib/appearance.check.ts
import assert from "node:assert";
import { applyAppearance } from "./appearance.ts";

const html = { dataset: {} as Record<string, string> };
const look = (chosen: string | null, computerIsLight: boolean) => {
  Object.assign(globalThis, {
    document: { documentElement: html },
    localStorage: { getItem: () => chosen },
    matchMedia: () => ({ matches: computerIsLight }),
  });
  applyAppearance();
  return html.dataset.look;
};

assert.equal(look(null, true), "dark", "who has chosen nothing is not surprised");
assert.equal(look("light", false), "light");
assert.equal(look("dark", true), "dark");
assert.equal(look("system", true), "light");
assert.equal(look("system", false), "dark");
assert.equal(look("something else", true), "dark");

// It runs in the head by its text alone.
new Function(`(${applyAppearance})()`)();
assert.equal(html.dataset.look, "dark");

console.log("appearance.check.ts OK");
