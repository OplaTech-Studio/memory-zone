"use client";

import { useState } from "react";

/**
 * Copies `text` and says how that went: "yes" for two seconds, "failed" until the next try. Said of
 * this text only, so another one that takes its place starts anew, and by the last try only: the
 * two seconds of a copy before do not take away what is said of this one.
 */
export function useCopied(text: string): ["" | "yes" | "failed", () => Promise<void>] {
  const [last, setLast] = useState<{ text: string; how: "yes" | "failed" } | null>(null);

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text);
      const done = { text, how: "yes" as const };
      setLast(done);
      setTimeout(() => setLast((now) => (now === done ? null : now)), 2000);
    } catch {
      // A browser may refuse, for example while another window has the focus, and offers no
      // clipboard at all to a page served over plain http.
      setLast({ text, how: "failed" });
    }
  };

  return [last?.text === text ? last.how : "", copy];
}
