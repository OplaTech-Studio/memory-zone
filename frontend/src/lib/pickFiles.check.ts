// Self-check: node --experimental-strip-types src/lib/pickFiles.check.ts
//
// Everything pinned here fails as a *successful-looking* upload rather than as an error, which
// is why each one is worth a test:
//
// 1. The relative path survives. It becomes the doc id, and without it two README.md files
//    from different folders are one document (backend: app/test_kb.py).
// 2. readAll() drains a directory. readEntries() caps at 100 per call, so one call truncates
//    every large folder and nobody is told.
// 3. Repository debris is held back. A dragged project folder is mostly node_modules, and
//    every README in it is a supported type, a plausible size and real prose — so extension
//    filtering alone lets thousands of them through, each costing an LLM extraction pass.
// 4. Nothing is dropped without a reason. An exclusion that cannot be seen and overridden is
//    the same failure as (1).
import assert from "node:assert";
import {
  classify,
  fromDrop,
  fromInput,
  isSupported,
  OVERRIDABLE,
  SKIP_LABELS,
  staticReason,
  uploadSummary,
  type PickedFile,
  type SkipReason,
  type UploadItem,
} from "./pickFiles.ts";

const at = (path: string, size = 5000): PickedFile =>
  ({ file: { size } as File, path, sha256: null });

// ── the extension filter ────────────────────────────────────────────────────
for (const good of ["a.md", "A.MD", "x/y/z.markdown", "spec.pdf", "notes.TXT", "r.docx",
                    "deck.pptx", "budget.XLSX"]) {
  assert.equal(isSupported(good), true, good);
}
// The legacy binary Office formats are refused here too: the backend has a specific
// message for them, but there is no reason to spend an upload to hear it.
for (const bad of ["main.ts", "logo.png", "Makefile", "a.md.bak", "doc.pdf.zip",
                   "old.doc", "old.ppt", "old.xls"]) {
  assert.equal(isSupported(bad), false, bad);
}

// ── junk vs documents ───────────────────────────────────────────────────────
const cases: [string, SkipReason | null][] = [
  // The case this whole filter exists for. Supported type, real prose, thousands of them.
  ["node_modules/react/README.md", "vendor"],
  ["frontend/node_modules/a/b/readme.md", "vendor"],
  [".git/COMMIT_EDITMSG.txt", "vendor"],
  [".github/PULL_REQUEST_TEMPLATE.md", "vendor"],
  ["dist/docs/api.md", "vendor"],
  ["backend/.venv/lib/site-packages/x/README.md", "vendor"],
  // Reported as unsupported, which is reached first and is the more accurate answer.
  ["docs/.DS_Store", "unsupported"],
  // A hidden file that *is* a supported type — the branch the line above never reaches.
  ["docs/.draft.md", "vendor"],
  // Same text in every repository on earth.
  ["LICENSE.md", "boilerplate"],
  ["docs/CHANGELOG.md", "boilerplate"],
  // Not boilerplate: often the only written record of how a team works.
  ["CONTRIBUTING.md", null],
  ["SECURITY.md", null],
  // Cannot be read at all.
  ["src/main.ts", "unsupported"],
  ["design/logo.png", "unsupported"],
  // The documents someone actually meant to upload.
  ["docs/api/README.md", null],
  ["handbook/onboarding.pdf", null],
  ["Team Handbook.docx", null],
];
for (const [path, expected] of cases) {
  assert.equal(staticReason(at(path)), expected, `${path} -> expected ${expected}`);
}

// A stub costs a full extraction pass and yields no fact.
assert.equal(staticReason(at("docs/todo.md", 40)), "tiny");
assert.equal(staticReason(at("docs/real.md", 5000)), null);
// Order: a stub inside node_modules is reported as vendor, the more explanatory reason.
assert.equal(staticReason(at("node_modules/x/readme.md", 40)), "vendor");

// Every reason must be sayable to a person, and unsupported must NOT be overridable —
// forcing it through only produces a 400 from the backend.
for (const r of Object.keys(SKIP_LABELS) as SkipReason[]) assert.ok(SKIP_LABELS[r].length > 0, r);
assert.ok(!OVERRIDABLE.includes("unsupported"), "an unsupported type cannot be forced through");
for (const r of ["vendor", "boilerplate", "tiny", "duplicate"] as SkipReason[]) {
  assert.ok(OVERRIDABLE.includes(r), `${r} must be overridable`);
}

// ── nothing is discarded, only moved ────────────────────────────────────────
const mixed = [
  at("docs/guide.md"),
  at("node_modules/react/README.md"),
  at("src/index.ts"),
  at("LICENSE.md"),
  at("docs/stub.md", 10),
];
const sorted = await classify(mixed);
assert.equal(sorted.files.length + sorted.skipped.length, mixed.length, "a file vanished");
assert.deepEqual(sorted.files.map((f) => f.path), ["docs/guide.md"]);
assert.deepEqual(
  sorted.skipped.map((s) => s.reason).sort(),
  ["boilerplate", "tiny", "unsupported", "vendor"],
);
// Held-back files keep their File handle, or "upload anyway" could not work.
assert.ok(sorted.skipped.every((s) => s.file && s.path), "a skipped file lost its handle");

// ── content de-duplication (needs crypto.subtle, as the browser has) ────────
const dup = async (name: string, body: string) => ({
  file: new File([body], name),
  path: name,
  sha256: null,
});
// Bodies well over MIN_BYTES, or these are held back as "tiny" before de-duplication is
// even reached — which is what the first version of this check actually measured.
const same = "the same handbook text, copied into two folders. ".repeat(12);
const deduped = await classify([
  await dup("a/handbook.md", same),
  await dup("b/handbook.md", same),
  await dup("c/other.md", "a genuinely different document about something else. ".repeat(12)),
]);
assert.deepEqual(
  deduped.files.map((f) => f.path),
  ["a/handbook.md", "c/other.md"],
  "identical content must upload once, and the first path must be the survivor",
);
assert.deepEqual(deduped.skipped.map((s) => [s.path, s.reason]), [["b/handbook.md", "duplicate"]]);

// The hash must survive classify(). It is what POST /kb/documents/diff compares, and without
// it every re-upload of an unchanged folder re-extracts every file — the exact cost the diff
// endpoint exists to remove. A hash that is silently dropped shows up as "everything modified",
// which looks like the feature working.
assert.ok(
  deduped.files.every((f) => typeof f.sha256 === "string" && f.sha256.length === 64),
  `classify() must keep the content hash: ${JSON.stringify(deduped.files.map((f) => f.sha256))}`,
);
assert.notEqual(deduped.files[0].sha256, deduped.files[1].sha256, "different files, different hash");

// ── the path, which is the whole reason folder upload works ─────────────────
// Distinct bodies per file: identical content is de-duplicated, correctly, so a fixture that
// reused one string would measure de-duplication rather than the path.
const asFile = (name: string, relative?: string) =>
  Object.assign(new File([`content of ${relative || name} `.repeat(30)], name),
    relative ? { webkitRelativePath: relative } : {});

const picked = await fromInput([
  asFile("README.md", "docs/api/README.md"),
  asFile("README.md", "docs/db/README.md"),
  asFile("loose.md"),
] as unknown as FileList);
assert.deepEqual(
  picked.files.map((f) => f.path),
  ["docs/api/README.md", "docs/db/README.md", "loose.md"],
  "the relative path must be kept — on the name alone these are one document",
);

// ── the drop path, including a folder deeper than one readEntries call ───────
interface FakeEntry {
  name: string;
  isFile: boolean;
  isDirectory: boolean;
  file?: (cb: (f: File) => void) => void;
  createReader?: () => { readEntries: (cb: (e: FakeEntry[]) => void) => void };
}

const fakeFile = (name: string, body = "x".repeat(5000)): FakeEntry => ({
  name,
  isFile: true,
  isDirectory: false,
  file: (cb) => cb(new File([body], name)),
});

// 250 files in one directory: readEntries hands them over 100 at a time and then returns []
// to signal the end. A single call would see only the first hundred.
const many = Array.from({ length: 250 }, (_, i) => fakeFile(`note-${i}.md`, `content ${i} `.repeat(40)));
const fakeDir = (name: string, children: FakeEntry[]): FakeEntry => {
  let cursor = 0;
  return {
    name,
    isFile: false,
    isDirectory: true,
    createReader: () => ({
      readEntries: (cb) => {
        const batch = children.slice(cursor, cursor + 100);
        cursor += batch.length;
        cb(batch);
      },
    }),
  };
};

const dropped = await fromDrop({
  items: [
    { webkitGetAsEntry: () => fakeDir("handbook", [...many, fakeFile("cover.png")]) },
    { webkitGetAsEntry: () => fakeDir("nested", [fakeDir("deep", [fakeFile("x.md")])]) },
    // The drag that would otherwise cost hours of shared-worker time.
    { webkitGetAsEntry: () => fakeDir("node_modules", [fakeFile("README.md")]) },
  ],
  files: [],
} as unknown as DataTransfer);

assert.equal(dropped.files.length, 251, `expected 251 documents, got ${dropped.files.length}`);
assert.equal(dropped.files[0].path, "handbook/note-0.md");
assert.ok(
  dropped.files.some((f) => f.path === "nested/deep/x.md"),
  "nested directories must be descended into",
);
assert.deepEqual(
  dropped.skipped.map((s) => [s.path, s.reason]).sort(),
  [["handbook/cover.png", "unsupported"], ["node_modules/README.md", "vendor"]],
);

// No entry API at all (older Safari): flat files must still upload.
const flat = await fromDrop({
  items: [{}],
  files: [new File(["x".repeat(5000)], "plain.md"), new File(["x"], "skip.png")],
} as unknown as DataTransfer);
assert.deepEqual(flat.files.map((f) => f.path), ["plain.md"]);
assert.deepEqual(flat.skipped.map((s) => s.reason), ["unsupported"]);

// ── what is said afterwards ──────────────────────────────────────────────────
const item = (state: UploadItem["state"], extra: Partial<UploadItem> = {}): UploadItem => ({
  ...at("a.md"),
  force: false,
  state,
  ...extra,
});
assert.equal(uploadSummary([]), "There are no files in what you chose.");
assert.equal(uploadSummary([item("held"), item("held")]), "Nothing was uploaded.");
assert.equal(uploadSummary([item("done")]), "1 file uploaded.");
assert.equal(
  uploadSummary([item("done", { replaced: true })]),
  "1 file uploaded in place of an older version.",
);
assert.equal(uploadSummary([item("failed"), item("held")]), "1 file could not be uploaded, 1 left out.");
assert.equal(
  uploadSummary([item("done", { replaced: true }), item("done"), item("failed"), item("held")]),
  "2 files uploaded, 1 of them in place of an older version, 1 could not be uploaded, 1 left out.",
);

console.log("pickFiles.check.ts OK");
