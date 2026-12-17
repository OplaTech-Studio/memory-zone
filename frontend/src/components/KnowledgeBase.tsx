"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import {
  AlertCircle,
  BookOpen,
  CheckCircle2,
  Clock,
  FolderUp,
  Loader2,
  RefreshCw,
  Upload,
  X,
  XCircle,
} from "lucide-react";
import { jwtFetch } from "@/lib/api";
import {
  fromDrop,
  fromInput,
  OVERRIDABLE,
  SKIP_LABELS,
  type Picked,
  type PickedFile,
  type SkipReason,
} from "@/lib/pickFiles";
import ConfirmDialog from "./ConfirmDialog";
import DocumentDrawer from "./DocumentDrawer";
import DocumentTree from "./DocumentTree";
import { nearestExisting } from "@/lib/docTree";

/** Mirrors one row of GET /kb/documents. */
export interface KbDocument {
  doc_id: string;
  title: string;
  filename: string | null;
  chars: number;
  chunks: number;
  uploaded_by: string;
  created_at: string | null;
  updated_at: string | null;
  /** chunks - done - failed. An inference, not a queue reading — see the note by the header. */
  pending: number;
  /** Exact: terminal rows the consumer wrote. */
  failed: number;
}

const ACCEPT = ".md,.markdown,.txt,.pdf,.docx,.pptx,.xlsx";

/**
 * Why a file was held back, merging two sources that look the same to the person choosing.
 *
 * `SkipReason` is decided locally from the path and the bytes. The three added here come from
 * POST /kb/documents/diff — what the *project* already holds — and they are the reason a
 * re-upload of a folder is now nearly free: `unchanged` is the common case and skipping it
 * costs nothing, where uploading it would sweep the document's facts and rebuild identical
 * ones at one LLM pass per chunk.
 */
type HeldReason = SkipReason | "unchanged" | "edited" | "collision";

const HELD_LABELS: Record<HeldReason, string> = {
  ...SKIP_LABELS,
  unchanged: "already in memory, byte-for-byte identical",
  edited: "edited here — re-uploading discards your corrections",
  collision: "its path collides with a different document already stored",
};

/** Everything except a collision can be forced through; a collision would 409. */
const HELD_OVERRIDABLE: HeldReason[] = [...OVERRIDABLE, "unchanged", "edited"];

interface HeldFile extends PickedFile {
  reason: HeldReason;
}

/** One file's trip through the upload loop, for the panel that shows the batch. */
interface QueueItem {
  /** Index-prefixed so two loose files with the same name stay two rows in the UI. */
  id: string;
  path: string;
  status: "waiting" | "uploading" | "done" | "failed";
  message?: string;
}

// Stop polling after this many ticks even if something still reads as pending. `pending` is
// chunks-minus-finished, so a chunk that dies without ever writing a terminal row leaves it
// stuck above zero forever — polling on that condition alone would never stop.
const MAX_POLLS = 24;
const POLL_MS = 5000;

export default function KnowledgeBase({
  projectId,
  token,
}: {
  projectId: string;
  token: string | null;
}) {
  const [documents, setDocuments] = useState<KbDocument[]>([]);
  // Starts true, and nothing ever sets it true from inside an effect. The first load is the
  // initial state rather than a state change, which keeps the effect free of a synchronous
  // setState — the thing the react-hooks lint rule is about, and the extra render it causes.
  // The Refresh button raises it again from an event handler, where that is fine.
  const [loading, setLoading] = useState(true);
  const [uploading, setUploading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [confirmDelete, setConfirmDelete] = useState<KbDocument | null>(null);
  const [deleting, setDeleting] = useState(false);
  // doc_id being re-queued, so its row can spin rather than look like a dead button.
  const [retrying, setRetrying] = useState<string | null>(null);
  const [dragging, setDragging] = useState(false);
  const [openDoc, setOpenDoc] = useState<string | null>(null);
  const [queue, setQueue] = useState<QueueItem[]>([]);
  const [held, setHeld] = useState<HeldFile[]>([]);
  const [folder, setFolder] = useState("");
  const [showSkipped, setShowSkipped] = useState(false);
  const fileInput = useRef<HTMLInputElement>(null);
  const folderInput = useRef<HTMLInputElement>(null);
  // A ref, not state: the upload loop reads it between files and a state value would be the
  // one captured when the loop started, so Stop would never be seen.
  const stopped = useRef(false);

  // webkitdirectory is not in React's InputHTMLAttributes, and it is the only way to make a
  // file picker choose a folder. Set on the DOM node directly rather than fighting the types.
  useEffect(() => {
    folderInput.current?.setAttribute("webkitdirectory", "");
  }, []);

  const fetchDocuments = useCallback(async () => {
    // Returning early here would leave `loading` true forever, because the finally below is
    // what clears it — and the panel would sit on "Loading…" for as long as no project was
    // selected, which reads as a hung request rather than as nothing to load.
    if (!projectId || !token) {
      setDocuments([]);
      setLoading(false);
      return;
    }
    try {
      const res = await jwtFetch(
        `/kb/documents?project_id=${encodeURIComponent(projectId)}`,
        token,
      );
      if (res.ok) {
        const body = await res.json();
        setDocuments(body.documents ?? []);
      } else {
        const body = await res.json().catch(() => ({}));
        setError(body.detail || "Could not load documents");
      }
    } catch {
      setError("Network error loading documents");
    } finally {
      setLoading(false);
    }
  }, [projectId, token]);

  useEffect(() => {
    void fetchDocuments();
  }, [fetchDocuments]);

  // Ingestion happens in another process with no way to notify a browser, so the choice is
  // polling or a stale table. Bounded by MAX_POLLS, because "until pending is zero" is not a
  // condition that always ends: pending is chunks-minus-finished, so a chunk that dies without
  // writing a terminal row leaves it above zero forever.
  //
  // The dependency is the *boolean*, not the array, and the counter lives in a ref. Depending
  // on `documents` re-ran this effect on every poll — tearing down the interval and starting a
  // fresh one with ticks back at 0 — so the bound above never actually applied and the page
  // polled for as long as it was open.
  const hasPending = documents.some((d) => d.pending > 0);
  const polls = useRef(0);
  useEffect(() => {
    if (!hasPending) {
      polls.current = 0;
      return;
    }
    const id = setInterval(() => {
      polls.current += 1;
      if (polls.current > MAX_POLLS) {
        clearInterval(id);
        return;
      }
      void fetchDocuments();
    }, POLL_MS);
    return () => clearInterval(id);
  }, [hasPending, fetchDocuments]);

  const uploadOne = async (
    item: PickedFile,
    force: boolean,
  ): Promise<{ ok: boolean; message: string }> => {
    const form = new FormData();
    form.append("project_id", projectId);
    // Re-extract even if the bytes match what is stored. Only ever true when someone pressed
    // "Upload anyway" on a file this page had already held back.
    if (force) form.append("force", "true");
    // The third argument sets the multipart filename. Without it the browser sends File.name,
    // which has the folder stripped — and the backend derives the document id from what it
    // receives, so "api/README.md" and "db/README.md" would arrive as the same document and
    // the second would replace the first. See slugify in app/services/kb.py.
    form.append("file", item.file, item.path);
    try {
      const res = await jwtFetch("/kb/documents", token!, {
        method: "POST",
        // Deliberately no Content-Type header: the browser has to set it itself so it can
        // include the multipart boundary. Setting it by hand produces a body the server
        // cannot parse, and the error says nothing about a missing boundary.
        body: form,
      });
      const body = await res.json().catch(() => ({}));
      if (res.ok) {
        return {
          ok: true,
          message:
            body.status === "unchanged"
              ? "unchanged, nothing queued"
              : body.replaced
                ? `replaced · ${body.chunks} chunk(s) queued`
                : `${body.chunks} chunk(s) queued`,
        };
      }
      // Verbatim. The backend distinguishes a scanned PDF from an unsupported type from a
      // document too large for the shared worker, and each message says what to do about it.
      // Collapsing them into "Upload failed" is the difference between "run OCR and retry"
      // and a mystery — and in a batch it is the difference between fixing one file and
      // re-uploading the folder.
      return { ok: false, message: body.detail || `HTTP ${res.status}` };
    } catch {
      return { ok: false, message: "Network error" };
    }
  };

  /**
   * Ask the project what uploading these files would actually change.
   *
   * This is what makes re-dropping a folder cheap. Without it, dropping the same documentation
   * folder twice re-extracts every file — a saga sweep plus one LLM pass per chunk — to rebuild
   * facts identical to the ones just deleted. With it, a folder where someone edited one file
   * costs one document instead of fifty.
   *
   * A failure here must not block the upload: the diff is an optimisation, and refusing to
   * upload because an optimisation was unavailable would be worse than paying for it. On error
   * every file is treated as changed, which is exactly the old behaviour.
   */
  const classifyAgainstProject = async (files: PickedFile[]): Promise<Map<string, HeldReason>> => {
    const verdicts = new Map<string, HeldReason>();
    if (!token || files.length === 0) return verdicts;
    try {
      const res = await jwtFetch("/kb/documents/diff", token, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          project_id: projectId,
          files: files.map((f) => ({ path: f.path, sha256: f.sha256 })),
        }),
      });
      if (!res.ok) return verdicts;
      const body = await res.json();
      for (const row of body.files ?? []) {
        // "new" and "modified" are work to do; only the other three are held back.
        if (row.status === "unchanged" || row.status === "edited" || row.status === "collision") {
          verdicts.set(row.path, row.status);
        }
      }
    } catch {
      // Network error: fall through with an empty map, i.e. upload everything.
    }
    return verdicts;
  };

  /**
   * Upload a selection one file at a time.
   *
   * Sequential, not Promise.all: every chunk of every document becomes an LLM extraction pass
   * on one shared worker, so parallel uploads would buy a faster progress bar and nothing else
   * while making Stop meaningless — the point of stopping is that the rest is never queued.
   * One failure also must not end the batch; a folder where one PDF is a scan should upload
   * the other forty.
   */
  const runQueue = async (picked: Picked, { force = false } = {}) => {
    if (!projectId || !token) return;
    setError(null);
    setNotice(null);

    // Forced uploads have already been held back once and deliberately released, so asking
    // again would only hold them back for the same reason.
    const verdicts = force ? new Map<string, HeldReason>() : await classifyAgainstProject(picked.files);
    const upload = picked.files.filter((f) => !verdicts.has(f.path));
    const heldNow: HeldFile[] = [
      ...picked.skipped,
      ...picked.files
        .filter((f) => verdicts.has(f.path))
        .map((f) => ({ ...f, reason: verdicts.get(f.path)! })),
    ];
    setHeld(heldNow);
    picked = { files: upload, skipped: [] };

    if (picked.files.length === 0) {
      setQueue([]);
      // "Everything was already in memory" is a success, not a failure — it is the whole
      // point of the diff — so it must not arrive in a red box looking like something broke.
      const unchanged = heldNow.filter((h) => h.reason === "unchanged").length;
      if (unchanged > 0 && unchanged === heldNow.length) {
        setNotice(
          `Nothing to do — all ${unchanged} file(s) are already in memory, byte for byte. ` +
            "No extraction was run.",
        );
      } else {
        setError(
          heldNow.length > 0
            ? `Nothing uploaded: all ${heldNow.length} file(s) were held back. See why below — most can be uploaded anyway.`
            : "No files found in that selection.",
        );
      }
      setShowSkipped(true);
      return;
    }

    setQueue(
      picked.files.map((f, i) => ({ id: `${i}:${f.path}`, path: f.path, status: "waiting" })),
    );
    setUploading(true);
    stopped.current = false;

    let ok = 0;
    let failed = 0;
    let stoppedAt = 0;
    for (const [i, f] of picked.files.entries()) {
      if (stopped.current) {
        stoppedAt = picked.files.length - i;
        break;
      }
      const id = `${i}:${f.path}`;
      setQueue((q) => q.map((it) => (it.id === id ? { ...it, status: "uploading" } : it)));
      const result = await uploadOne(f, force);
      if (result.ok) ok += 1;
      else failed += 1;
      setQueue((q) =>
        q.map((it) =>
          it.id === id
            ? { ...it, status: result.ok ? "done" : "failed", message: result.message }
            : it,
        ),
      );
    }

    setUploading(false);
    if (fileInput.current) fileInput.current.value = "";
    if (folderInput.current) folderInput.current.value = "";

    const parts = [`${ok} uploaded`];
    if (failed) parts.push(`${failed} failed`);
    if (stoppedAt) parts.push(`${stoppedAt} not started (stopped)`);
    const unchanged = heldNow.filter((h) => h.reason === "unchanged").length;
    if (unchanged) parts.push(`${unchanged} unchanged, not re-extracted`);
    const other = heldNow.length - unchanged;
    if (other) parts.push(`${other} held back`);
    setNotice(`${parts.join(" · ")}. Ingestion continues in the background.`);

    polls.current = 0;
    await fetchDocuments();
  };

  // Retry one document, from the text the backend already stores. Not a re-upload: the person
  // looking at a failed row in this table is usually not the person who still has the file,
  // and the dead-letter topic — the other way back — expires with the broker's retention and
  // needs a shell in the pod. POST /kb/documents/{doc_id}/reingest needs neither.
  const handleRetry = async (doc: KbDocument) => {
    if (!token) return;
    setRetrying(doc.doc_id);
    setError(null);
    try {
      const res = await jwtFetch(
        `/kb/documents/${encodeURIComponent(doc.doc_id)}/reingest?project_id=${encodeURIComponent(projectId)}`,
        token,
        { method: "POST" },
      );
      const body = await res.json().catch(() => ({}));
      if (res.ok) {
        setNotice(
          `"${doc.title}" re-queued — ${body.chunks} chunk(s) being extracted again in the background.`,
        );
        // Reset the poll budget: the table is about to have pending work again, and the
        // counter may already have run out while this document sat there failed.
        polls.current = 0;
        await fetchDocuments();
      } else {
        setError(body.detail || "Retry failed");
      }
    } finally {
      setRetrying(null);
    }
  };

  const handleDelete = async () => {
    if (!confirmDelete || !token) return;
    setDeleting(true);
    setError(null);
    try {
      const res = await jwtFetch(
        `/kb/documents/${encodeURIComponent(confirmDelete.doc_id)}?project_id=${encodeURIComponent(projectId)}`,
        token,
        { method: "DELETE" },
      );
      const body = await res.json().catch(() => ({}));
      if (res.ok) {
        setNotice(
          `"${confirmDelete.title}" removed from the index. Its facts are being deleted from the graph in the background.`,
        );
        setConfirmDelete(null);
        await fetchDocuments();
      } else {
        setError(body.detail || "Delete failed");
      }
    } finally {
      setDeleting(false);
    }
  };

  return (
    <div className="space-y-5">
      <div className="bg-panel border border-line rounded-xl p-5 space-y-4">
        <div className="flex flex-col sm:flex-row justify-between items-start sm:items-center gap-3">
          <div>
            <h2 className="text-sm font-semibold text-ink">Knowledge Base</h2>
            <p className="text-xs text-muted max-w-2xl mt-0.5">
              Documents the team uploads so this project&apos;s memory knows what the project
              is. Best for what is <span className="text-ink-2 font-medium">not</span> in the repo — a
              spec on Confluence, a decision from a chat, onboarding knowledge. An agent reads
              files in the repo directly, cheaper and never stale.
            </p>
          </div>
          <button
            type="button"
            onClick={() => {
              setLoading(true);
              void fetchDocuments();
            }}
            disabled={loading}
            className="btn-second flex items-center gap-1.5 text-xs px-3 py-1.5 shrink-0 cursor-pointer disabled:opacity-50"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${loading ? "animate-spin motion-reduce:animate-none" : ""}`} />
            <span>Refresh</span>
          </button>
        </div>

        <div
          onDragOver={(e) => {
            e.preventDefault();
            if (projectId && !uploading) setDragging(true);
          }}
          onDragLeave={() => setDragging(false)}
          onDrop={(e) => {
            e.preventDefault();
            setDragging(false);
            if (!projectId || uploading) return;
            void fromDrop(e.dataTransfer).then(runQueue);
          }}
          className={`flex flex-col items-center justify-center gap-3 border border-dashed rounded-xl py-8 px-6 text-center transition-colors ${
            !projectId || uploading
              ? "border-line bg-panel-2/50"
              : dragging
                ? "border-ink bg-panel-2"
                : "border-line-strong hover:border-faint bg-panel-2/30"
          }`}
        >
          <input
            ref={fileInput}
            type="file"
            multiple
            accept={ACCEPT}
            className="hidden"
            onChange={(e) => void fromInput(e.target.files).then(runQueue)}
          />
          <input
            ref={folderInput}
            type="file"
            multiple
            className="hidden"
            // No accept filter: a directory picker ignores it, and pickFiles drops the
            // unsupported files itself so a dragged repo does not become a wall of 400s.
            onChange={(e) => void fromInput(e.target.files).then(runQueue)}
          />

          {!projectId ? (
            <>
              <Upload className="w-5 h-5 text-faint" aria-hidden="true" />
              <span className="text-xs text-muted">
                Select a project before uploading
              </span>
            </>
          ) : uploading ? (
            <>
              <Loader2 className="w-5 h-5 text-ink animate-spin motion-reduce:animate-none" />
              <span className="text-xs font-medium text-ink-2">
                Uploading {queue.filter((q) => q.status !== "waiting").length} of {queue.length}…
              </span>
              <button
                type="button"
                onClick={() => {
                  stopped.current = true;
                }}
                className="flex items-center gap-1.5 text-xs border border-line hover:border-red-500/40 hover:text-red-400 text-ink-2 font-medium rounded-lg px-3 py-1.5 transition-colors cursor-pointer"
              >
                <X className="w-3.5 h-3.5" />
                <span>Stop after this file</span>
              </button>
            </>
          ) : (
            <>
              <Upload className={`w-5 h-5 ${dragging ? "text-ink" : "text-muted"}`} aria-hidden="true" />
              <span className="text-xs font-medium text-ink-2">
                Drag files or a folder here
              </span>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => fileInput.current?.click()}
                  className="btn-accent flex items-center gap-1.5 text-xs px-3.5 py-1.5 cursor-pointer"
                >
                  <Upload className="w-3.5 h-3.5" />
                  <span>Choose files</span>
                </button>
                <button
                  type="button"
                  onClick={() => folderInput.current?.click()}
                  className="btn-second flex items-center gap-1.5 text-xs px-3.5 py-1.5 cursor-pointer"
                >
                  <FolderUp className="w-3.5 h-3.5" />
                  <span>Choose folder</span>
                </button>
              </div>
              <span className="text-[11px] text-muted">
                .md · .txt · .pdf · .docx — anything else in a folder is skipped. Files upload
                one at a time; re-uploading the same path replaces that document.
              </span>
            </>
          )}
        </div>

        {error && (
          <div role="alert" className="flex items-start gap-2 text-xs bg-red-500/10 border border-red-500/25 text-red-400 rounded-lg px-3 py-2.5">
            <AlertCircle className="w-4 h-4 shrink-0 mt-px" />
            <span className="leading-relaxed">{error}</span>
          </div>
        )}
        {notice && (
          <div role="status" className="flex items-start gap-2 text-xs bg-emerald-500/10 border border-emerald-500/25 text-emerald-400 rounded-lg px-3 py-2.5">
            <Clock className="w-4 h-4 shrink-0 mt-px" />
            <span className="leading-relaxed">{notice}</span>
          </div>
        )}

        {held.length > 0 && (
          <div className="border border-line rounded-lg overflow-hidden">
            <button
              type="button"
              onClick={() => setShowSkipped((v) => !v)}
              className="w-full flex items-center justify-between gap-3 px-4 py-2.5 bg-panel-2 hover:bg-panel-3 transition-colors cursor-pointer text-left"
            >
              <span className="text-xs font-medium text-ink-2">
                {held.length} file(s) not uploaded
              </span>
              <span className="text-xs text-muted">
                {showSkipped ? "Hide" : "Review"}
              </span>
            </button>

            {showSkipped && (
              <div className="divide-y divide-line">
                {(Object.keys(HELD_LABELS) as HeldReason[])
                  .map((reason) => [reason, held.filter((h) => h.reason === reason)] as const)
                  .filter(([, group]) => group.length > 0)
                  .map(([reason, group]) => (
                    <div key={reason} className="px-4 py-2.5">
                      <div className="flex items-center justify-between gap-3">
                        <span className="text-xs text-ink-2">
                          <span className="font-medium text-ink">{group.length}</span>{" "}
                          {HELD_LABELS[reason]}
                        </span>
                        {HELD_OVERRIDABLE.includes(reason) ? (
                          <button
                            type="button"
                            disabled={uploading}
                            onClick={() =>
                              void runQueue(
                                { files: group.map(({ file, path, sha256 }) => ({ file, path, sha256 })), skipped: [] },
                                { force: true },
                              )
                            }
                            className="text-xs font-medium text-ink hover:underline shrink-0 cursor-pointer disabled:opacity-40 disabled:no-underline"
                          >
                            Upload these anyway
                          </button>
                        ) : (
                          <span className="text-[11px] text-faint shrink-0">cannot be read</span>
                        )}
                      </div>
                      <p className="text-[11px] text-muted font-mono truncate mt-0.5">
                        {group
                          .slice(0, 3)
                          .map((f) => f.path)
                          .join(" · ")}
                        {group.length > 3 && ` · +${group.length - 3} more`}
                      </p>
                    </div>
                  ))}
              </div>
            )}
          </div>
        )}

        {queue.length > 0 && (
          <div className="border border-line rounded-lg overflow-hidden">
            <div className="flex items-center justify-between gap-3 px-4 py-2.5 bg-panel-2 border-b border-line">
              <span className="text-xs font-medium text-ink-2">
                This upload ({queue.filter((q) => q.status === "done").length}/{queue.length})
                {held.length > 0 && (
                  <span className="ml-2 font-normal text-muted">
                    · {held.length} held back
                  </span>
                )}
              </span>
              {!uploading && (
                <button
                  type="button"
                  onClick={() => {
                    setQueue([]);
                    setHeld([]);
                  }}
                  className="text-xs text-muted hover:text-ink transition-colors cursor-pointer"
                >
                  Clear
                </button>
              )}
            </div>
            <ul className="max-h-64 overflow-y-auto divide-y divide-line">
              {queue.map((item) => (
                <li key={item.id} className="flex items-center gap-2.5 px-4 py-2">
                  <span className="shrink-0">
                    {item.status === "done" ? (
                      <CheckCircle2 className="w-3.5 h-3.5 text-emerald-400" />
                    ) : item.status === "failed" ? (
                      <XCircle className="w-3.5 h-3.5 text-red-400" />
                    ) : item.status === "uploading" ? (
                      <Loader2 className="w-3.5 h-3.5 text-ink animate-spin motion-reduce:animate-none" />
                    ) : (
                      <Clock className="w-3.5 h-3.5 text-faint" />
                    )}
                  </span>
                  <span
                    className={`font-mono text-[11px] truncate ${
                      item.status === "failed" ? "text-red-400" : "text-ink-2"
                    }`}
                    title={item.path}
                  >
                    {item.path}
                  </span>
                  {item.message && (
                    <span
                      className={`text-[11px] ml-auto shrink-0 max-w-[45%] truncate ${
                        item.status === "failed" ? "text-red-400" : "text-muted"
                      }`}
                      title={item.message}
                    >
                      {item.message}
                    </span>
                  )}
                </li>
              ))}
            </ul>
          </div>
        )}
      </div>

      <div className="bg-panel border border-line rounded-xl overflow-hidden">
        <div className="px-5 py-4 border-b border-line">
          <h3 className="font-semibold text-sm text-ink">
            Documents{documents.length > 0 && ` (${documents.length})`}
          </h3>
          <p className="text-xs text-muted mt-0.5 leading-relaxed">
            Folders come from the paths files were uploaded under. Click a document to read the
            extracted text and the facts memory took from it.{" "}
            <span className="font-medium text-ink-2">Failed</span> is exact.{" "}
            <span className="font-medium text-ink-2">Pending</span> is chunks minus finished, not a
            reading of the queue — a chunk that dies without reporting is counted here too.
          </p>
        </div>

        {documents.length === 0 ? (
          <div className="px-5 py-14 text-center">
            <BookOpen className="w-6 h-6 text-faint mx-auto mb-2" aria-hidden="true" />
            <p className="text-xs text-muted">
              {!projectId
                ? "Select a project to see its documents."
                : loading
                  ? "Loading…"
                  : "No documents yet."}
            </p>
          </div>
        ) : (
          <DocumentTree
            documents={documents}
            // Guarded rather than passed raw: deleting the last file in a folder leaves this
            // pointing at a folder that no longer exists, and an empty page with no way back
            // reads as the panel having broken.
            folder={nearestExisting(documents, folder)}
            onNavigate={setFolder}
            onOpen={setOpenDoc}
            onDelete={setConfirmDelete}
            onRetry={handleRetry}
            retrying={retrying}
          />
        )}
      </div>

      <DocumentDrawer
        // Remount per document, so its state cannot carry over from the last one opened.
        key={openDoc ?? "closed"}
        docId={openDoc}
        projectId={projectId}
        token={token}
        onClose={() => setOpenDoc(null)}
        onSaved={() => void fetchDocuments()}
      />

      <ConfirmDialog
        open={confirmDelete !== null}
        onClose={() => setConfirmDelete(null)}
        onConfirm={() => void handleDelete()}
        title="Delete this document?"
        message={
          confirmDelete
            ? `"${confirmDelete.title}" and every fact extracted from it are removed from this project's memory. Facts that other documents or conversations also support are kept. This cannot be undone — re-upload the file to restore it.`
            : ""
        }
        confirmLabel="Delete document"
        loading={deleting}
      />
    </div>
  );
}
