/**
 * Turning a drop or a file picker into the list of documents worth uploading.
 *
 * Split out of KnowledgeBase.tsx because it is the only part of folder upload with real logic
 * — three browser APIs that each have a trap, plus the judgement about what is a document and
 * what is repository debris — and because all of that can be checked without a browser (see
 * pickFiles.check.ts).
 *
 * Two things here are load-bearing.
 *
 * **Every file carries its relative path, not its name.** That path is sent as the multipart
 * filename and becomes the document id: the backend's slugify keeps it, so "api/README.md" and
 * "db/README.md" stay two documents. Sending only the name makes the second upload mean
 * "replace the first", which succeeds, reports success, and loses a document.
 *
 * **Exclusion is a recommendation, never a silent drop.** Everything rejected here is handed
 * back with a reason so the UI can show it and offer to upload it anyway. A filter that quietly
 * discards a file someone meant to upload is the same failure as the collision above — an
 * upload that looks completely successful and is missing something.
 */

/** What the backend's parse_document accepts. Anything else is refused with a 400. */
export const SUPPORTED = [
  ".md", ".markdown", ".txt", ".pdf", ".docx", ".pptx", ".xlsx",
] as const;

/**
 * Directories whose contents are somebody else's files, or a build product.
 *
 * This is the check that decides whether dragging a project folder is useful or ruinous: a
 * single `node_modules` routinely holds several thousand README.md files, every one of them a
 * supported type, a plausible size and real prose. Without this they upload — and each one is
 * an LLM extraction pass on the one shared worker, so a careless drag becomes hours of blocked
 * ingestion for every project and a knowledge base describing other people's packages.
 */
const VENDOR_DIRS = new Set([
  "node_modules", "bower_components", "vendor", "Pods", "site-packages",
  "dist", "build", "out", "target", "coverage", "bin", "obj",
  ".next", ".nuxt", "__pycache__", ".venv", "venv", ".tox",
  ".mypy_cache", ".pytest_cache", ".terraform", ".gradle",
]);

/**
 * Filenames that are the same text in every repository on earth.
 *
 * Deliberately narrow. CONTRIBUTING and SECURITY are *not* here: they are generic in open
 * source and often the only written record of how a team actually works. Excluding a document
 * that carries real knowledge is the expensive mistake; including a licence is a cheap one.
 */
const BOILERPLATE = new Set([
  "license", "licence", "copying", "notice", "authors", "patents", "changelog",
]);

/**
 * Below this, a file cannot say enough to be worth an extraction pass.
 *
 * A stub README ("# api\n\nTODO") still costs a full LLM call and contributes no fact, so it is
 * pure spend. Applied to the raw bytes, which for PDF and docx is a floor rather than a
 * measure of content — the backend refuses a text-free PDF properly, by trying to read it.
 */
const MIN_BYTES = 200;

export type SkipReason = "unsupported" | "vendor" | "boilerplate" | "tiny" | "duplicate";

/** Why a file was held back, in words for the person who chose it. */
export const SKIP_LABELS: Record<SkipReason, string> = {
  unsupported: "This type cannot be read. Use Markdown, text, PDF, .docx, .pptx or .xlsx.",
  vendor: "Hidden, or in a folder for dependencies or build output.",
  boilerplate: "Standard text such as a licence or a changelog.",
  tiny: "Almost empty.",
  duplicate: "The same content as another file you chose.",
};

/** Only these can be overridden — an unsupported type would just come back a 400. */
export const OVERRIDABLE: SkipReason[] = ["vendor", "boilerplate", "tiny", "duplicate"];

export interface PickedFile {
  file: File;
  /** Relative path with "/" separators, e.g. "docs/api/README.md". */
  path: string;
  /**
   * Hex SHA-256 of the file's bytes, or null where the platform would not produce one.
   *
   * Computed anyway for de-duplication, and kept because POST /kb/documents/diff turns it into
   * the answer to "would uploading this change anything" — which is what lets a folder people
   * edit one file at a time cost one extraction instead of fifty. null means unknown, and
   * unknown must resolve to "upload it": a wrong skip loses an update with nothing reported.
   */
  sha256: string | null;
}

export interface SkippedFile extends PickedFile {
  reason: SkipReason;
}

export interface Picked {
  files: PickedFile[];
  skipped: SkippedFile[];
}

/** One chosen file on its way into memory. */
export interface UploadItem extends PickedFile {
  state: "waiting" | "uploading" | "done" | "failed" | "held";
  /** Send it even if memory holds the same bytes. */
  force: boolean;
  /** Why it was not uploaded. */
  note?: string;
  /** The button that sends it after all. Without one, sending it again changes nothing. */
  again?: "Upload anyway" | "Try again" | "Upload";
  replaced?: boolean;
}

/** What became of an upload, in one sentence. The reasons stand with the files. */
export function uploadSummary(items: UploadItem[]): string {
  if (items.length === 0) return "There are no files in what you chose.";
  const count = (state: UploadItem["state"]) => items.filter((i) => i.state === state).length;
  if (count("held") === items.length) return "Nothing was uploaded.";

  const done = count("done");
  const replaced = items.filter((i) => i.replaced).length;
  const all = replaced === done;
  return (
    [
      { n: done, what: all ? "uploaded in place of an older version" : "uploaded" },
      { n: all ? 0 : replaced, what: "of them in place of an older version" },
      { n: count("failed"), what: "could not be uploaded" },
      { n: count("held"), what: "left out" },
    ]
      .filter(({ n }) => n > 0)
      .map(({ n, what }, i) => `${n}${i === 0 ? ` file${n === 1 ? "" : "s"}` : ""} ${what}`)
      .join(", ") + "."
  );
}

function lastSegment(path: string): string {
  return path.slice(path.lastIndexOf("/") + 1);
}

function stem(name: string): string {
  const dot = name.lastIndexOf(".");
  return dot > 0 ? name.slice(0, dot) : name;
}

export function isSupported(path: string): boolean {
  const name = path.toLowerCase();
  return SUPPORTED.some((ext) => name.endsWith(ext));
}

/**
 * Everything decidable from the path and the size alone.
 *
 * Order matters: a README inside node_modules must report "vendor", not "boilerplate". The
 * reason shown is what someone uses to decide whether the filter was wrong, so the most
 * explanatory one has to win.
 */
export function staticReason({ file, path }: PickedFile): SkipReason | null {
  const parts = path.split("/");
  const dirs = parts.slice(0, -1);
  // A leading dot covers .git, .github, .idea, .vscode and every cache that follows the
  // convention, without naming each one.
  if (dirs.some((d) => VENDOR_DIRS.has(d) || d.startsWith("."))) return "vendor";
  if (!isSupported(path)) return "unsupported";
  const name = lastSegment(path);
  if (name.startsWith(".")) return "vendor";
  if (BOILERPLATE.has(stem(name).toLowerCase())) return "boilerplate";
  if (file.size < MIN_BYTES) return "tiny";
  return null;
}

/**
 * Content hash, or null where the platform will not provide one.
 *
 * crypto.subtle exists only in a secure context, so this returns null over plain http (local
 * development) and de-duplication simply does not happen there. That is the right way round:
 * a missing hash must mean "upload it", never "drop it".
 */
async function sha256(file: File): Promise<string | null> {
  if (!globalThis.crypto?.subtle) return null;
  try {
    const digest = await crypto.subtle.digest("SHA-256", await file.arrayBuffer());
    return Array.from(new Uint8Array(digest))
      .map((b) => b.toString(16).padStart(2, "0"))
      .join("");
  } catch {
    return null;
  }
}

/**
 * Sort a selection into what to upload and what to hold back, with a reason for each.
 *
 * De-duplication is by content, not by name: the same handbook copied into two folders is one
 * document's worth of facts and two extraction bills, and the graph would then hold both under
 * different ids with nothing marking them as the same thing. The first path wins, so the
 * survivor is stable rather than whichever the filesystem happened to enumerate last.
 */
export async function classify(files: PickedFile[]): Promise<Picked> {
  const kept: PickedFile[] = [];
  const skipped: SkippedFile[] = [];
  const seen = new Set<string>();

  for (const f of files) {
    const reason = staticReason(f);
    if (reason) {
      skipped.push({ ...f, reason });
      continue;
    }
    const hash = await sha256(f.file);
    if (hash !== null && seen.has(hash)) {
      skipped.push({ ...f, reason: "duplicate" });
      continue;
    }
    if (hash !== null) seen.add(hash);
    kept.push({ ...f, sha256: hash });
  }
  return { files: kept, skipped };
}

/** Files chosen through <input type="file">, with or without webkitdirectory. */
export function fromInput(list: FileList | null): Promise<Picked> {
  return classify(
    Array.from(list ?? []).map((file) => ({
      file,
      // webkitRelativePath is set only by a directory picker; a plain multi-select leaves it "".
      path: (file as File & { webkitRelativePath?: string }).webkitRelativePath || file.name,
      sha256: null, // filled in by classify, which has to read the bytes anyway
    })),
  );
}

type Entry = FileSystemEntry & {
  isFile: boolean;
  isDirectory: boolean;
};

function entryFile(entry: FileSystemFileEntry): Promise<File> {
  return new Promise((resolve, reject) => entry.file(resolve, reject));
}

/**
 * Read a directory completely.
 *
 * readEntries() returns at most 100 entries per call and an empty array to mean "that was all",
 * so a single call silently truncates any folder with more files in it — the failure looks like
 * a partial upload nobody asked for, and only on large folders.
 */
function readAll(reader: FileSystemDirectoryReader): Promise<Entry[]> {
  return new Promise((resolve, reject) => {
    const all: Entry[] = [];
    const next = () =>
      reader.readEntries((batch) => {
        if (batch.length === 0) return resolve(all);
        all.push(...(batch as Entry[]));
        next();
      }, reject);
    next();
  });
}

async function walk(entry: Entry, prefix: string, out: PickedFile[]): Promise<void> {
  const path = prefix ? `${prefix}/${entry.name}` : entry.name;
  if (entry.isFile) {
    out.push({ file: await entryFile(entry as FileSystemFileEntry), path, sha256: null });
    return;
  }
  if (entry.isDirectory) {
    // Descend even into a vendor directory rather than pruning here: the count of what was
    // excluded is what tells someone the filter did something, and "1,240 files in dependency
    // folders" is the line that stops them wondering where their documents went.
    const children = await readAll((entry as FileSystemDirectoryEntry).createReader());
    for (const child of children) await walk(child, path, out);
  }
}

/**
 * Files from a drop, descending into any folders.
 *
 * dataTransfer.files alone cannot do this: a dropped folder appears there as one unusable
 * zero-byte entry, so "drag a folder in" silently uploads nothing. The entry API is the only
 * way down, and it has one rule that decides whether this works at all — every
 * webkitGetAsEntry() must be called *synchronously*, before the first await. The
 * DataTransferItemList is emptied when the drop handler returns, so entries grabbed after an
 * await come back null and the drop looks like it contained nothing.
 */
export async function fromDrop(dt: DataTransfer): Promise<Picked> {
  const entries = Array.from(dt.items ?? [])
    .map((item) => (item.webkitGetAsEntry?.() ?? null) as Entry | null)
    .filter((e): e is Entry => e !== null);

  if (entries.length === 0) {
    // No entry API (older Safari). Flat files still work; folders are simply not there.
    return classify(
      Array.from(dt.files ?? []).map((file) => ({ file, path: file.name, sha256: null })),
    );
  }

  const out: PickedFile[] = [];
  for (const entry of entries) await walk(entry, "", out);
  return classify(out);
}
