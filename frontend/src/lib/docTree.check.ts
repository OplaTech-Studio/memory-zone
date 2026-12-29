// Self-check: node --experimental-strip-types src/lib/docTree.check.ts
//
// The tree is derived from `filename` on every render, so a mistake here does not throw — it
// shows the wrong documents in a folder, or hides some entirely, and looks like a correct page.
// Four things are pinned:
//
// 1. Counts roll up through *every* ancestor, not just the immediate parent. Otherwise a deep
//    tree shows "0 files" at the top and the documents read as lost.
// 2. Only immediate children are listed. A folder that also listed its grandchildren would
//    show the same document at several depths.
// 3. A document with no path lands at the root, named. A row that renders blank reads as a bug.
// 4. Navigating to a folder that no longer exists walks up instead of showing an empty page
//    with no way back.
import assert from "node:assert";
import {
  crumbs,
  folderIndex,
  listFolder,
  nearestExisting,
  readingStatus,
  type TreeDocument,
} from "./docTree.ts";

const doc = (
  filename: string | null,
  extra: Partial<TreeDocument> = {},
): TreeDocument => ({
  doc_id: (filename ?? "untitled").replace(/[^A-Za-z0-9_-]+/g, "-"),
  title: filename ?? "Untitled",
  filename,
  pending: 0,
  failed: 0,
  ...extra,
});

const docs: TreeDocument[] = [
  doc("docs/api/internal/auth.md", { pending: 2 }),
  doc("docs/api/public.md", { failed: 1 }),
  doc("docs/guide.pdf"),
  doc("handbook/onboarding.docx"),
  doc("root-note.md"),
  doc(null), // uploaded through the API with an explicit doc_id, no path
];

// ── 1. counts roll up through every ancestor ────────────────────────────────
const index = folderIndex(docs);
assert.deepEqual(
  [...index.keys()].sort(),
  ["docs", "docs/api", "docs/api/internal", "handbook"],
  "every ancestor folder must exist, not only the deepest",
);
assert.equal(index.get("docs")!.files, 3, "docs must count files nested any depth below it");
assert.equal(index.get("docs/api")!.files, 2);
assert.equal(index.get("docs/api/internal")!.files, 1);
// A stalled ingestion three levels down has to be visible at the top, or nobody finds it.
// Counted in documents: two parts of one document are one place to look at.
assert.equal(index.get("docs")!.pending, 1, "pending must roll up from a grandchild");
assert.equal(index.get("docs")!.failed, 1);
assert.equal(index.get("handbook")!.pending, 0);

// ── 2. a folder lists its immediate children only ───────────────────────────
const root = listFolder(docs, "");
assert.deepEqual(
  root.map((n) => `${n.kind}:${n.name}`),
  // Folders first, then files, each alphabetical and case-insensitively so ("root" before
  // "Untitled": sensitivity "base" ignores case, which is what a person expects of a list).
  ["folder:docs", "folder:handbook", "file:root-note.md", "file:Untitled"],
  JSON.stringify(root.map((n) => n.name)),
);
assert.deepEqual(
  listFolder(docs, "docs").map((n) => `${n.kind}:${n.name}`),
  ["folder:api", "file:guide.pdf"],
  "docs must not list api's children as its own",
);
assert.deepEqual(
  listFolder(docs, "docs/api").map((n) => `${n.kind}:${n.name}`),
  ["folder:internal", "file:public.md"],
);
assert.deepEqual(listFolder(docs, "docs/api/internal").map((n) => n.name), ["auth.md"]);
assert.deepEqual(listFolder(docs, "nope"), [], "an unknown folder is empty, not a crash");

// A file is reachable from exactly one folder — the same document appearing at two depths
// would let someone delete it from one place and still see it in the other.
const everywhere = ["", "docs", "docs/api", "docs/api/internal", "handbook"]
  .flatMap((at) => listFolder(docs, at).filter((n) => n.kind === "file"))
  .map((n) => (n as { doc: TreeDocument }).doc.doc_id);
assert.equal(new Set(everywhere).size, everywhere.length, "a document appeared in two folders");
assert.equal(everywhere.length, docs.length, "a document is not reachable from any folder");

// ── 3. a document with no path is at the root, and is named ─────────────────
const orphan = root.find((n) => n.kind === "file" && n.name === "Untitled");
assert.ok(orphan, "a document with no filename must appear at the root");

// Windows separators and stray slashes come from real uploads, not from tests.
assert.deepEqual(
  listFolder([doc("docs\\win\\note.md")], "docs/win").map((n) => n.name),
  ["note.md"],
  "backslash separators must be normalised",
);
assert.deepEqual(listFolder([doc("/leading/slash.md")], "leading").map((n) => n.name), ["slash.md"]);

// ── 4. breadcrumbs and recovery ─────────────────────────────────────────────
assert.deepEqual(crumbs("docs/api/internal"), [
  { name: "docs", path: "docs" },
  { name: "api", path: "docs/api" },
  { name: "internal", path: "docs/api/internal" },
]);
assert.deepEqual(crumbs(""), []);

assert.equal(nearestExisting(docs, "docs/api/internal"), "docs/api/internal");
// The last file in a folder was deleted while the view was pointing at it.
assert.equal(nearestExisting(docs, "docs/api/internal/gone"), "docs/api/internal");
assert.equal(nearestExisting(docs, "handbook/deleted/deeper"), "handbook");
assert.equal(nearestExisting(docs, "vanished"), "", "falls back to the root, never to nowhere");
assert.equal(nearestExisting([], "docs/api"), "");

// ── 5. what the status says ─────────────────────────────────────────────────
// The inferred number says "about", the counted one does not (see frontend/AGENTS.md).
assert.deepEqual(readingStatus({ chunks: 12, pending: 0, failed: 0 }), { failed: null, left: null });
assert.deepEqual(readingStatus({ chunks: 61, pending: 14, failed: 2 }), {
  failed: "2 of 61 parts could not be read. Their facts are missing.",
  left: "About 14 of 61 parts left to read",
});
assert.equal(readingStatus({ chunks: 1, pending: 1, failed: 0 }).left, "Not read yet");
assert.match(readingStatus({ chunks: 1, pending: 0, failed: 1 }).failed!, /^Could not be read\./);
assert.match(
  readingStatus({ chunks: 1, pending: 1, failed: 0, waiting: "waiting for quota" }).left!,
  /^Not read yet\. .*usage limit.* by itself/,
  "a wait of hours does not say what for",
);

// ── 6. dates: UTC without a zone and with an offset are the same moment ─────

console.log("docTree.check.ts OK");
