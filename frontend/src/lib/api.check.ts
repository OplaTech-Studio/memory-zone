// Self-check: node --experimental-strip-types src/lib/api.check.ts
import assert from "node:assert";

// jwtFetch touches window/fetch at call time, so stub both before importing the module.
type Init = RequestInit & { headers?: Record<string, string> };

const fired: string[] = [];
let nextStatus = 200;
let lastUrl = "";
let lastInit: Init = {};

(globalThis as unknown as { window: unknown }).window = {
  dispatchEvent: (e: Event) => fired.push(e.type),
};
globalThis.fetch = (async (url: string, init: Init) => {
  lastUrl = url;
  lastInit = init;
  return { status: nextStatus, ok: nextStatus < 400 } as Response;
}) as unknown as typeof fetch;

const { normalizeApiBase, jwtFetch, mcpUrl, SESSION_EXPIRED_EVENT } = await import(
  "./api.ts"
);

// A scheme-less host must not stay relative — it would resolve against the page origin.
assert.equal(normalizeApiBase("api.example.com"), "https://api.example.com");
assert.equal(normalizeApiBase("https://api.example.com"), "https://api.example.com");
assert.equal(normalizeApiBase("http://localhost:8080"), "http://localhost:8080");
assert.equal(normalizeApiBase("https://api.example.com/"), "https://api.example.com");
assert.equal(normalizeApiBase("  api.example.com  "), "https://api.example.com");
// Unset means same origin — the backend serves this UI.
assert.equal(normalizeApiBase(undefined), "");
assert.equal(normalizeApiBase(""), "");

// MCP lives on the same service at /mcp — never the retired /mcp/sse.
(globalThis as unknown as { window: { location: { origin: string } } }).window.location = {
  origin: "http://localhost:8080",
};
assert.equal(mcpUrl(), "http://localhost:8080/mcp");

// The token rides as a Bearer header, and callers' own headers survive.
await jwtFetch("/projects", "tok", { headers: { "Content-Type": "application/json" } });
assert.equal(lastUrl, "/projects");
assert.equal(lastInit.headers?.Authorization, "Bearer tok");
assert.equal(lastInit.headers?.["Content-Type"], "application/json");

// A healthy response must NOT end the session.
assert.deepEqual(fired, []);

// 401 on a JWT call means the session is gone — that is the whole point of the wrapper.
nextStatus = 401;
const res = await jwtFetch("/projects", "expired-tok");
assert.equal(res.status, 401, "the response is still returned to the caller");
assert.deepEqual(fired, [SESSION_EXPIRED_EVENT]);

// Other failures are the caller's problem, not a logout.
nextStatus = 500;
await jwtFetch("/projects", "tok");
assert.equal(fired.length, 1, "only 401 signs the user out");

console.log("api.check.ts OK");
