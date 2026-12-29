"use client";

import { useEffect, useRef } from "react";

/** What lies over the page right now, the topmost last. */
const layers: object[] = [];

const STOPS = "button, a[href], input, textarea, select, summary, [tabindex='0']";

/**
 * What a thing that lies over the page owes the keyboard. Escape closes the topmost one. Given the
 * ref, it also gets the focus (on `data-focus`, or its first control) and gives it back when it is
 * closed. With `modal` the Tab key stays in it, because what is behind cannot be used.
 */
export function useLayer<T extends HTMLElement = HTMLDivElement>(open: boolean, close: () => void, modal = true) {
  const ref = useRef<T>(null);
  const onEscape = useRef(close);
  useEffect(() => {
    onEscape.current = close;
  });

  useEffect(() => {
    if (!open) return;
    const me = {};
    layers.push(me);
    const box = ref.current;
    const before = document.activeElement as HTMLElement | null;
    const stops = () =>
      [...(box?.querySelectorAll<HTMLElement>(STOPS) ?? [])].filter((e) => !e.matches(":disabled") && e.offsetParent);
    if (box && !box.contains(before)) (box.querySelector<HTMLElement>("[data-focus]") ?? stops()[0])?.focus();

    const onKey = (e: KeyboardEvent) => {
      // A <dialog> of the browser looks after itself, and Escape may belong to an input method.
      if (layers.at(-1) !== me || e.isComposing || document.querySelector("dialog[open]")) return;
      if (e.key === "Escape") onEscape.current();
      if (e.key !== "Tab" || !box || !modal) return;
      const all = stops();
      const at = all.indexOf(document.activeElement as HTMLElement);
      if (at > 0 && at < all.length - 1) return;
      if (at === (e.shiftKey ? all.length - 1 : 0) && all.length > 1) return;
      e.preventDefault();
      all.at(e.shiftKey ? -1 : 0)?.focus();
    };
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("keydown", onKey);
      layers.splice(layers.indexOf(me), 1);
      if (box) before?.focus();
    };
  }, [open, modal]);

  return ref;
}
