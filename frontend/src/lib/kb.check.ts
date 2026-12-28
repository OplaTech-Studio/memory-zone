// Self-check: node --experimental-strip-types src/lib/kb.check.ts
//
// What the Knowledge Base page says when a request fails. Pinned because each of these reads as
// a working page when it breaks: a detail that is not text crashes the render, a reworded one
// hides "run OCR first", and a lost connection without a message looks like nothing was clicked.
import assert from "node:assert";
import { kbRequest } from "./kb.ts";

const answer = (status: number, body: string) => {
  globalThis.fetch = async () => new Response(body, { status });
};

answer(200, '{"documents":[]}');
assert.deepEqual(await kbRequest("t", ""), { ok: true, body: { documents: [] } });

answer(400, '{"detail":"It is most likely a scan, which needs OCR first."}');
assert.deepEqual(await kbRequest("t", ""), {
  ok: false,
  error: "It is most likely a scan, which needs OCR first.",
  retry: false,
});

answer(404, '{"detail":"No document \'x\' in this project"}');
const missing = await kbRequest("t", "/x", {}, 'Could not delete "x".');
assert.ok(!missing.ok && missing.error === "Could not delete \"x\". No document 'x' in this project");

// FastAPI answers a malformed request with a list, and a crash with plain text.
for (const [status, body] of [[422, '{"detail":[{"msg":"field required"}]}'], [500, "Internal Server Error"]] as const) {
  answer(status, body);
  const res = await kbRequest("t", "");
  assert.ok(!res.ok && res.error.includes(`HTTP ${status}`), body);
  assert.equal(!res.ok && res.retry, status === 500);
}

globalThis.fetch = async () => {
  throw new TypeError("Failed to fetch");
};
const offline = await kbRequest("t", "", {}, "Could not load the documents.");
assert.ok(!offline.ok && offline.retry);
assert.equal(!offline.ok && offline.error, "Could not reach the server. Check your connection and try again.");

console.log("kb.check.ts OK");
