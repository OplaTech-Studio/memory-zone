// Made when it is needed: a browser too old to have it still shows the page.
let letters: Intl.Segmenter | undefined;

/** At most `max` units of a text, with "…" for what is left out. Never a part of what is read as one
 *  letter: accents, and the parts of a flag or a family, are characters of their own in some texts. */
export function clip(text: string, max: number): string {
  if (text.length <= max) return text;
  letters ??= new Intl.Segmenter(undefined, { granularity: "grapheme" });
  return text.slice(0, letters.segment(text).containing(max - 1)!.index) + "…";
}
