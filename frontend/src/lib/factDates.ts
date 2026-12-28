import { parseDate } from "./formatDate.ts";

/** The end dates the API sends with a fact. */
export interface FactEnd {
  invalid_at?: string | null;
  expired_at?: string | null;
}

/** When a fact stopped being true, or null while it holds. The rule of the MCP server (`_dated`
 *  in mcp_server.py): either date ends it, and one in the future has not ended it yet. */
export function endedAt(fact: FactEnd, now = Date.now()): string | null {
  return [fact.invalid_at, fact.expired_at].find((d) => d && parseDate(d).getTime() <= now) ?? null;
}
