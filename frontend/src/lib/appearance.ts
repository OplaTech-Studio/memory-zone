/** What a person chose; "system" follows the setting of the computer. */
export type Appearance = "system" | "light" | "dark";

/**
 * Puts the look of the page on <html>, where globals.css has the colours for it. Dark for everybody
 * who has chosen nothing. It also runs as a script in the head, before anything is drawn, so nothing
 * outside of it may be used here.
 */
export function applyAppearance() {
  let choice: string | null = null;
  try {
    choice = localStorage.getItem("appearance");
  } catch {} // no storage: dark
  const light = choice === "light" || (choice === "system" && matchMedia("(prefers-color-scheme: light)").matches);
  document.documentElement.dataset.look = light ? "light" : "dark";
}

const listeners = new Set<() => void>();
const changed = () => {
  applyAppearance();
  listeners.forEach((listener) => listener());
};

let computer: MediaQueryList | undefined;

/** Calls when the look or the choice changes: here, in another tab, or in the settings of the computer. */
export function onAppearance(listener: () => void) {
  if (!computer) {
    computer = matchMedia("(prefers-color-scheme: light)");
    computer.addEventListener("change", changed);
    window.addEventListener("storage", changed);
  }
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

export const chosenAppearance = () => (localStorage.getItem("appearance") ?? "dark") as Appearance;

export function chooseAppearance(choice: Appearance) {
  localStorage.setItem("appearance", choice);
  changed();
}
