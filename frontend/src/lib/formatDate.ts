const DATE = new Intl.DateTimeFormat("en-GB", {
  day: "numeric",
  month: "short",
  year: "numeric",
  hour: "2-digit",
  minute: "2-digit",
});

/** A date of the API. Where it names no time zone it means UTC, which a browser takes for local. */
export function parseDate(iso: string): Date {
  return new Date(/(Z|[+-]\d\d:\d\d)$/.test(iso) ? iso : `${iso}Z`);
}

/** "28 Dec 2026, 14:05" in the time zone of the reader; "" when there is no readable date. */
export function formatDate(iso: string | null | undefined): string {
  const date = parseDate(iso ?? "");
  return Number.isNaN(date.getTime()) ? "" : DATE.format(date);
}
