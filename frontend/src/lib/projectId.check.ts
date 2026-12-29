// Self-check: node --experimental-strip-types src/lib/projectId.check.ts
// Cases mirror the backend's app/test_groups.py so the two rules can't drift apart.
import assert from "node:assert";
import { isValidProjectId, projectIdFromName, shortProjectName, toProjectId } from "./projectId.ts";

// What the backend rejects (app/test_groups.py).
assert.equal(isValidProjectId("qc agent"), false, "a space must be rejected");
assert.equal(isValidProjectId("qc.agent"), false, "punctuation must be rejected");
assert.equal(isValidProjectId(""), false, "empty must be rejected");
assert.equal(isValidProjectId("proj__x"), false, "the agent separator must be rejected");

// What the backend accepts — must pass through untouched.
for (const good of ["qc-agent", "qc_agent", "cam-meta", "Proj123"]) {
  assert.equal(isValidProjectId(good), true, good);
  assert.equal(toProjectId(good), good, `${good} must not be rewritten`);
}

// The case from the UI.
assert.equal(toProjectId("my app"), "my-app");
assert.equal(toProjectId("qc.agent"), "qc-agent");
assert.equal(toProjectId("a__b__c"), "a_b_c");

// The invariant that matters: anything non-empty typed in becomes something the backend takes.
for (const messy of ["my app", "qc.agent", "proj__x", "  ", "!!!", "___", "Tên Dự Án", "a/b\\c"]) {
  assert.equal(isValidProjectId(toProjectId(messy)), true, `toProjectId("${messy}") must be valid`);
}

assert.equal(projectIdFromName("  Blog Backend! "), "blog-backend");
assert.equal(projectIdFromName("Cửa hàng trà sữa Đà Lạt"), "cua-hang-tra-sua-da-lat", "a letter with a mark is still that letter");
assert.equal(projectIdFromName("???"), "", "a name without a usable character has no id");

assert.equal(shortProjectName("github.com/acme/shop"), "acme/shop");
for (const kept of ["Blog Backend", "acme/shop", "v1.2/notes", "example.com"]) {
  assert.equal(shortProjectName(kept), kept);
}

console.log("projectId.check.ts OK");
