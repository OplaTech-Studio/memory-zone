// Self-check: node --experimental-strip-types src/lib/marks.check.ts
import assert from "node:assert";
import { finds, withoutMarks } from "./marks.ts";

assert.equal(withoutMarks("Đồ án Đà Lạt"), "do an da lat");

assert.ok(finds("thu ha")("Hôm qua Thu Hà bảo"), "words without marks find those with marks");
assert.ok(finds(" Thu Hà ")("thu hà".normalize("NFD")), "marks may be stored apart from their letters");
assert.ok(!finds("hà")("hạ tầng"), "a mark that was typed has to be there");
assert.ok(finds("VNP_tmn")("?vnp_TmnCode=1"));
assert.ok(finds("")("anything"));

console.log("marks.check.ts OK");
