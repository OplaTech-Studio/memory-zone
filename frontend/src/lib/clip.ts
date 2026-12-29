/** At most `max` units of a text, with "…" for what is left out. Never half an emoji, and never a
 *  letter without its accents, which are characters of their own in some texts. */
export function clip(text: string, max: number): string {
  if (text.length <= max) return text;
  let end = max - 1;
  while (end > 0 && /^[\p{M}\u200d\udc00-\udfff]/u.test(text.slice(end, end + 1))) end--;
  return text.slice(0, end) + "…";
}
