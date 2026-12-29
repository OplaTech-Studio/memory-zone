"use client";

import { useSyncExternalStore } from "react";
import { onAppearance } from "@/lib/appearance";

/** The look that is on screen, for what is drawn on a canvas and cannot use the colours of the styles. */
export function useLook(): "light" | "dark" {
  return useSyncExternalStore(
    onAppearance,
    () => (document.documentElement.dataset.look === "light" ? "light" : "dark"),
    () => "dark",
  );
}
