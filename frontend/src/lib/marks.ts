/** Letters without their marks, in lower case: "Đà Lạt" -> "da lat". */
export function withoutMarks(text: string): string {
  return text.toLowerCase().normalize("NFD").replace(/[\u0300-\u036f]/g, "").replace(/đ/g, "d");
}

/**
 * Tells of a text whether it holds what was typed. As in the search of the server, words typed
 * without marks find those with marks, and marks that were typed have to be there.
 */
export function finds(typed: string): (text: string) => boolean {
  const words = typed.trim().toLowerCase().normalize("NFC");
  const plain = withoutMarks(words) === words;
  return (text) => (plain ? withoutMarks(text) : text.toLowerCase().normalize("NFC")).includes(words);
}
