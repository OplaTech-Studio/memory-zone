import { NO_CONNECTION, errorText, jwtFetch } from "./api.ts";

export type KbResult<T> =
  | { ok: true; body: T }
  /** `retry`: the same request may work later, because the request itself was not the problem. */
  | { ok: false; error: string; retry: boolean };

/**
 * A request below /kb/documents, with an error a person can act on.
 *
 * `detail` of the server is passed on word for word: it tells a scan without text from an
 * unsupported type from a file that is too large, and what to do about each. `failure` is the
 * sentence put before it, for the requests whose detail does not say what was attempted.
 */
export async function kbRequest<T>(
  token: string | null,
  path: string,
  init: Parameters<typeof jwtFetch>[2] = {},
  failure = "",
): Promise<KbResult<T>> {
  try {
    const res = await jwtFetch(`/kb/documents${path}`, token, init);
    if (res.ok) return { ok: true, body: await res.json() };
    const body = await res.json().catch(() => null);
    const detail = errorText(
      body?.detail,
      `The server answered with an error (HTTP ${res.status}). Try again in a moment.`,
    );
    return {
      ok: false,
      error: failure ? `${failure} ${detail}` : detail,
      retry: res.status >= 500,
    };
  } catch {
    return {
      ok: false,
      error: NO_CONNECTION,
      retry: true,
    };
  }
}
