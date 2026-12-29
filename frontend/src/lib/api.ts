// Empty = same origin: the backend serves this UI, so API calls are relative. Set
// NEXT_PUBLIC_API_BASE only when running the UI on its own dev server (npm run dev).
//
// A scheme-less value (e.g. "api.example.com") would make every fetch() a RELATIVE url that the
// browser resolves against the page origin, so a scheme is forced onto anything non-empty.
export function normalizeApiBase(raw: string | undefined): string {
  const value = raw?.trim().replace(/\/+$/, "");
  if (!value) return "";
  return /^https?:\/\//.test(value) ? value : `https://${value}`;
}

export const API_BASE = normalizeApiBase(process.env.NEXT_PUBLIC_API_BASE);

/** Where agents reach the MCP server: the same service, at /mcp (stateless Streamable HTTP). */
export function mcpUrl(): string {
  const origin = API_BASE || (typeof window === "undefined" ? "" : window.location.origin);
  return `${origin}/mcp`;
}

/** Dispatched when a JWT-authenticated request comes back 401, with the token it was sent with:
 *  that session is over, which need not be the one that is open now. */
export const SESSION_EXPIRED_EVENT = "auth:session-expired";

/**
 * fetch() for endpoints authenticated by the *JWT*, which expires (1 day, server-side).
 *
 * A 401 here means the session is gone, and the app must stop pretending otherwise: without
 * this the dashboard kept rendering because its data calls use a separate API key — those
 * never expire — so the user sat on a live-looking dashboard where every management action
 * silently failed and only logout worked.
 *
 * Use plain fetch() for API-key endpoints: a 401 there means one revoked key, not a dead
 * session, and signing the user out over it would be wrong.
 */
export async function jwtFetch(
  path: string,
  token: string | null,
  init: RequestInit & { headers?: Record<string, string> } = {},
): Promise<Response> {
  const res = await fetch(`${API_BASE}${path}`, {
    ...init,
    headers: { ...init.headers, Authorization: `Bearer ${token}` },
  });
  if (res.status === 401) {
    window.dispatchEvent(new CustomEvent(SESSION_EXPIRED_EVENT, { detail: token }));
  }
  return res;
}

/**
 * Ends the session on the server, where its token would work for a day: also a copy of it, or
 * one left in the browser of another machine. Never throws. Whoever signs out is signed out here
 * at once, also when the server is away, and a 401 only says that the session was over before.
 */
export async function endSession(token: string): Promise<void> {
  try {
    await fetch(`${API_BASE}/auth/logout`, {
      method: "POST",
      headers: { Authorization: `Bearer ${token}` },
      keepalive: true, // the page may be closed right after
    });
  } catch {
    // The token then ends by itself, a day after the sign-in.
  }
}

/** What every view says when fetch() itself fails. */
export const NO_CONNECTION = "Could not reach the server. Check your connection and try again.";

/**
 * Error texts the API writes for the programs that call it, and what a person reads instead.
 * An empty one says nothing at all, so the caller's own sentence is shown.
 */
const FOR_PROGRAMS: [string, string][] = [
  ["internal error", ""],
  ["Graphiti engine", "The server is still starting. Try again in a minute."],
  ["Graph data was deleted but", "Only a part was deleted. Do the same again to delete the rest."],
];

/**
 * The reason a request failed, for a person. Most `detail` texts say what to do next and are
 * shown as they are; `fallback` stands in where there is none, or a list of field errors.
 */
export function errorText(detail: unknown, fallback: string): string {
  if (typeof detail !== "string" || !detail) return fallback;
  const known = FOR_PROGRAMS.find(([start]) => detail.startsWith(start));
  return known ? known[1] || fallback : detail;
}
