/**
 * Grouping knowledge-base documents into the folders they were uploaded from.
 *
 * No backend change is involved and none is needed: `kb_documents.filename` already holds the
 * relative path the browser sent, so the structure is in the data and was simply never shown —
 * the listing rendered `doc_id`, which is that path with the slashes flattened.
 *
 * Derived rather than stored, deliberately. A `folder` column would be a second copy of
 * something `filename` already says, and the two would disagree the first time one was written
 * without the other. It also keeps folders honest about what they are: a view of where files
 * came from, not a thing that can be renamed — renaming one would change every `doc_id` beneath
 * it, and `doc_id` is the saga name, so a rename means deleting and re-extracting every
 * document in the folder.
 */

/** One row of GET /kb/documents, as far as this module cares. */
export interface TreeDocument {
  doc_id: string;
  title: string;
  filename: string | null;
  pending: number;
  failed: number;
}

export interface FolderNode {
  kind: "folder";
  /** Segment name, e.g. "api". */
  name: string;
  /** Full path from the root, e.g. "docs/api". Also the navigation key. */
  path: string;
  /** Documents anywhere beneath this folder, however deep. */
  files: number;
  /**
   * How many of them are not finished, and how many have parts that failed. Documents and not
   * parts: the folder answers "where do I have to look", the document "how much is missing".
   */
  pending: number;
  failed: number;
}

export interface FileNode<T extends TreeDocument> {
  kind: "file";
  /** Last path segment, e.g. "README.md" — the filename, not the slugified id. */
  name: string;
  doc: T;
}

export type Node<T extends TreeDocument> = FolderNode | FileNode<T>;

/**
 * Split a stored path into its folder segments and its filename.
 *
 * A document with no `filename` — written before paths were sent, or created through the API
 * with an explicit doc_id — belongs at the root rather than nowhere. Falling back to the title
 * keeps it nameable; a row that renders as an empty line reads as a broken page.
 */
function locate<T extends TreeDocument>(doc: T): { dirs: string[]; name: string } {
  const raw = (doc.filename ?? "").replace(/\\/g, "/").replace(/^\/+|\/+$/g, "");
  if (!raw) return { dirs: [], name: doc.title || doc.doc_id };
  const parts = raw.split("/").filter((p) => p && p !== ".");
  const name = parts.pop() ?? doc.doc_id;
  return { dirs: parts, name };
}

/** Every folder path that exists, with counts rolled up from everything beneath it. */
export function folderIndex<T extends TreeDocument>(docs: T[]): Map<string, FolderNode> {
  const index = new Map<string, FolderNode>();
  for (const doc of docs) {
    const { dirs } = locate(doc);
    // Every ancestor, not just the immediate parent: "docs" must exist and count this file
    // even when the file is at "docs/api/internal/README.md". Otherwise a deep tree shows an
    // empty folder at the top and the documents look lost.
    for (let depth = 1; depth <= dirs.length; depth += 1) {
      const path = dirs.slice(0, depth).join("/");
      const node = index.get(path) ?? {
        kind: "folder" as const,
        name: dirs[depth - 1],
        path,
        files: 0,
        pending: 0,
        failed: 0,
      };
      node.files += 1;
      if (doc.pending > 0) node.pending += 1;
      if (doc.failed > 0) node.failed += 1;
      index.set(path, node);
    }
  }
  return index;
}

/**
 * What to show inside one folder: its immediate subfolders, then its own files.
 *
 * `at` is "" for the root. Folders sort before files and each group sorts by name, which is
 * what every file browser does — mixing them by date would make a folder move around as
 * documents inside it are re-ingested.
 */
export function listFolder<T extends TreeDocument>(docs: T[], at: string): Node<T>[] {
  const prefix = at ? `${at}/` : "";
  const index = folderIndex(docs);

  const folders: FolderNode[] = [];
  for (const node of index.values()) {
    if (!node.path.startsWith(prefix)) continue;
    const rest = node.path.slice(prefix.length);
    if (rest && !rest.includes("/")) folders.push(node); // immediate children only
  }

  const files: FileNode<T>[] = [];
  for (const doc of docs) {
    const { dirs, name } = locate(doc);
    if (dirs.join("/") === at) files.push({ kind: "file", name, doc });
  }

  const byName = (a: { name: string }, b: { name: string }) =>
    a.name.localeCompare(b.name, undefined, { numeric: true, sensitivity: "base" });
  return [...folders.sort(byName), ...files.sort(byName)];
}

/** Breadcrumb segments for a folder path: `[{name, path}]`, root excluded. */
export function crumbs(at: string): { name: string; path: string }[] {
  if (!at) return [];
  const parts = at.split("/");
  return parts.map((name, i) => ({ name, path: parts.slice(0, i + 1).join("/") }));
}

/**
 * The deepest folder at or above `at` that still exists.
 *
 * Needed because the current folder is view state while the documents are fetched: deleting
 * the last file in a folder, or a poll that returns a re-ingested set, can leave the view
 * pointing at a folder that no longer has anything in it. Walking up beats showing an empty
 * page with no way back.
 */
export function nearestExisting<T extends TreeDocument>(docs: T[], at: string): string {
  if (!at) return "";
  const index = folderIndex(docs);
  const parts = at.split("/");
  while (parts.length > 0) {
    const path = parts.join("/");
    if (index.has(path)) return path;
    parts.pop();
  }
  return "";
}

/**
 * How far a document has been read, in words.
 *
 * The two numbers are not of one kind and must not sound alike. `failed` is counted: the worker
 * recorded each of these parts. `pending` is all parts minus the finished ones, so a part that
 * was lost without a record is in it too, hence "about".
 */
export function readingStatus({
  chunks,
  pending,
  failed,
  waiting,
}: {
  chunks: number;
  pending: number;
  failed: number;
  waiting?: string | null;
}): { failed: string | null; left: string | null } {
  const why =
    waiting === "waiting for quota"
      ? ". The AI model of the server has reached its usage limit. Reading goes on by itself when the limit is lifted"
      : waiting === "waiting for the model"
        ? ". The AI model or the graph database of the server cannot be reached. Reading goes on by itself when it is back"
        : "";
  return {
    failed:
      failed === 0
        ? null
        : failed >= chunks
          ? "Could not be read. Memory has no facts from it."
          : `${failed} of ${chunks} parts could not be read. Their facts are missing.`,
    left:
      pending === 0
        ? null
        : (pending >= chunks ? "Not read yet" : `About ${pending} of ${chunks} parts left to read`) +
          (why && `${why}.`),
  };
}
