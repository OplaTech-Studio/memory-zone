// Mirrors the backend's app/groups.py `scope_error(value, "project_id")`.
//
// A project id becomes a Graphiti group_id, which Graphiti restricts to [a-zA-Z0-9_-], and
// "__" is reserved as the agent-scope separator (project_of splits on the first one). The id
// is also the primary key, so a bad one cannot be renamed afterwards — the project is simply
// broken and every memory call against it 500s. Normalize before it can be submitted.

const VALID_PROJECT_ID = /^[a-zA-Z0-9_-]+$/;

export function isValidProjectId(value: string): boolean {
  return VALID_PROJECT_ID.test(value) && !value.includes("__");
}

/** Coerce free text into a submittable project id: "my app" -> "my-app". */
export function toProjectId(raw: string): string {
  return raw
    .replace(/[^a-zA-Z0-9_-]+/g, "-") // spaces and punctuation collapse to a dash
    .replace(/_{2,}/g, "_"); // "__" is the reserved agent separator
}

/** A stable colour per project, so the same project looks the same everywhere it appears. */
export function projectColor(id: string): string {
  let h = 0;
  for (const ch of id) h = (h * 31 + ch.charCodeAt(0)) % 360;
  return `hsl(${h} 70% 58%)`;
}
