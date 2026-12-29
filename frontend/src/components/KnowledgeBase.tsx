"use client";

import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from "react";
import { AlertCircle, FolderUp, Upload as UploadIcon, X } from "lucide-react";
import { nearestExisting } from "@/lib/docTree";
import { kbRequest } from "@/lib/kb";
import { latestRequest } from "@/lib/latestRequest";
import {
  fromDrop,
  fromInput,
  OVERRIDABLE,
  SKIP_LABELS,
  SUPPORTED,
  uploadSummary,
  type Picked,
  type PickedFile,
  type UploadItem,
} from "@/lib/pickFiles";
import ConfirmDialog from "./ConfirmDialog";
import DocumentDrawer from "./DocumentDrawer";
import DocumentTree from "./DocumentTree";

/** Mirrors one row of GET /kb/documents. */
export interface KbDocument {
  doc_id: string;
  title: string;
  filename: string | null;
  chars: number;
  chunks: number;
  uploaded_by: string;
  updated_at: string | null;
  /** chunks - done - failed. An inference, not a reading of the queue. */
  pending: number;
  /** Exact: terminal rows the worker wrote. */
  failed: number;
  /** "waiting for quota" or "waiting for the model" while the reading cannot go on. */
  waiting: string | null;
}

interface Upload {
  projectId: string;
  running: boolean;
  /** Set by the Stop button, read between two files. */
  stopping: boolean;
  items: UploadItem[];
  /** "2 of 6", without the files that stay from the upload before. */
  progress?: string;
  /** The files could not even be opened. */
  problem?: string;
}

// Outside the component: an upload goes on while someone looks at another page of the
// dashboard, and which files did not make it has to be there when they come back.
let upload: Upload | null = null;
const listeners = new Set<() => void>();

function setUpload(next: Upload | null) {
  upload = next;
  listeners.forEach((listener) => listener());
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

const IN_MEMORY: Partial<UploadItem> = {
  state: "held",
  force: true,
  note: "Already in memory, nothing changed.",
  again: "Upload anyway",
};

/**
 * Which of these files need no upload, or need a decision first.
 *
 * This is what makes dropping a folder a second time cheap: without it every file is read again
 * at one LLM pass per part, to rebuild the facts it already has. If the question fails, every
 * file is uploaded; refusing because an optimisation is unavailable would be worse.
 */
async function compareWithProject(projectId: string, token: string, files: PickedFile[]) {
  const known = new Map<string, Partial<UploadItem>>();
  if (files.length === 0) return known;
  const res = await kbRequest<{
    files: { path: string; status: string; stored_path: string | null }[];
  }>(token, "/diff", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      project_id: projectId,
      files: files.map(({ path, sha256 }) => ({ path, sha256 })),
    }),
  });
  if (!res.ok) return known;
  for (const { path, status, stored_path } of res.body.files) {
    if (status === "unchanged") known.set(path, IN_MEMORY);
    if (status === "edited") {
      known.set(path, {
        ...IN_MEMORY,
        note: "The text kept here may have been corrected by hand. Uploading the file replaces it.",
      });
    }
    if (status === "collision") {
      known.set(path, {
        state: "held",
        note: `Its path is too similar to "${stored_path}", so one would replace the other. Rename the file or its folder, then upload it.`,
      });
    }
  }
  return known;
}

async function sendFile(
  projectId: string,
  token: string,
  item: UploadItem,
): Promise<Partial<UploadItem>> {
  const form = new FormData();
  form.append("project_id", projectId);
  if (item.force) form.append("force", "true");
  // The third argument is the multipart filename. Without it the browser sends File.name, which
  // has no folder, and the backend derives the document id from it: "api/README.md" and
  // "db/README.md" would be one document and the second would replace the first.
  form.append("file", item.file, item.path);
  // No Content-Type header: only the browser knows the multipart boundary.
  const res = await kbRequest<{ status: string; replaced: boolean }>(token, "", {
    method: "POST",
    body: form,
  });
  if (!res.ok) {
    return { state: "failed", note: res.error, again: res.retry ? "Try again" : undefined };
  }
  if (res.body.status === "unchanged") return IN_MEMORY;
  return { state: "done", replaced: res.body.replaced };
}

/**
 * Upload a selection, one file after the other.
 *
 * Not in parallel: every part of every document waits for the same workers, so nothing would be
 * read sooner, and Stop could no longer keep the rest from being sent. A file that fails does
 * not end the upload. `keep` are files of the upload before that still wait for a decision.
 */
async function runUpload(
  projectId: string,
  token: string,
  picking: Promise<Picked>,
  { force = false, keep = [] as UploadItem[] } = {},
) {
  if (upload?.running) return;
  const update = (patch: Partial<Upload>) => setUpload({ ...upload!, ...patch });
  const askBeforeClosing = (e: BeforeUnloadEvent) => e.preventDefault();
  window.addEventListener("beforeunload", askBeforeClosing);
  setUpload({ projectId, running: true, stopping: false, items: [] });
  try {
    const { files, skipped } = await picking;
    // Forced files were held back once and then released by hand; do not ask again.
    const known = force ? new Map() : await compareWithProject(projectId, token, files);
    const items: UploadItem[] = [
      // Field by field: a file sent once more still carries the note of the last time.
      ...files.map(({ file, path, sha256 }) => ({
        file,
        path,
        sha256,
        force,
        state: "waiting" as const,
        ...known.get(path),
      })),
      ...skipped.map(({ reason, ...f }) => ({
        ...f,
        state: "held" as const,
        // Only this page left them out, so what the project says about them still counts.
        force: false,
        note: SKIP_LABELS[reason],
        again: OVERRIDABLE.includes(reason) ? ("Upload anyway" as const) : undefined,
      })),
      ...keep,
    ];
    const total = items.filter((i) => i.state === "waiting").length;
    let sent = 0;
    for (const [i, item] of items.entries()) {
      if (item.state !== "waiting") continue;
      if (upload!.stopping) {
        items[i] = { ...item, state: "held", note: "Not sent, because you stopped.", again: "Upload" };
      } else {
        items[i] = { ...item, state: "uploading" };
        sent += 1;
        update({ items: [...items], progress: `${sent} of ${total}` });
        items[i] = { ...item, ...(await sendFile(projectId, token, item)) };
      }
    }
    update({ items });
  } catch {
    update({ problem: "Could not open the files you chose. Choose them again." });
  } finally {
    window.removeEventListener("beforeunload", askBeforeClosing);
    update({ running: false });
  }
}

/** One upload: how far it is, then what became of it and which files need something. */
function UploadPanel({
  latest: { projectId, running, stopping, items, progress, problem },
  elsewhere,
  token,
}: {
  latest: Upload;
  /** It goes to another project than the one on the page. */
  elsewhere: boolean;
  token: string | null;
}) {
  const current = items.find((i) => i.state === "uploading");

  const groups = new Map<string, UploadItem[]>();
  for (const item of items) {
    if (item.note) groups.set(item.note, [...(groups.get(item.note) ?? []), item]);
  }
  const sorted = [...groups].sort(
    ([, a], [, b]) => Number(b[0].state === "failed") - Number(a[0].state === "failed"),
  );

  return (
    <section aria-label="Upload" className="bg-panel border border-line rounded-xl overflow-hidden">
      <div className="px-5 py-3.5 flex items-start justify-between gap-4">
        <div role="status" className="min-w-0 text-xs text-muted leading-relaxed">
          <p className="text-sm font-semibold text-ink">
            {!running
              ? (problem ?? uploadSummary(items))
              : current
                ? `Uploading ${progress}${elsewhere ? " to another project" : ""}`
                : "Looking through the files…"}
          </p>
          {current && (
            <>
              <p className="text-ink-2 break-words">{current.path}</p>
              <p>
                Keep this browser tab open until all files are sent. You can look at other pages of
                the dashboard meanwhile.
              </p>
            </>
          )}
          {!running && items.some((i) => i.state === "done") && (
            <p>
              Memory now reads what you uploaded. That goes on without this page, and the list
              below shows how far it is.
            </p>
          )}
        </div>
        {running ? (
          items.some((i) => i.state === "waiting") && (
            <button
              type="button"
              disabled={stopping}
              onClick={() => setUpload({ ...upload!, stopping: true })}
              className="btn-second text-xs px-3 py-1.5 shrink-0 cursor-pointer disabled:opacity-50"
            >
              {stopping ? "Stopping…" : "Stop after this file"}
            </button>
          )
        ) : (
          <button
            type="button"
            onClick={() => setUpload(null)}
            aria-label="Close upload result"
            title="Close"
            className="p-1.5 hover:bg-panel-3 rounded-md text-muted hover:text-ink transition-colors cursor-pointer shrink-0"
          >
            <X className="w-4 h-4" />
          </button>
        )}
      </div>

      {sorted.length > 0 && (
        <ul className="border-t border-line divide-y divide-line">
          {sorted.map(([note, group]) => {
            const { state, again, force } = group[0];
            const paths = group.map((i) => i.path);
            return (
              <li key={note} className="px-5 py-3 flex items-start justify-between gap-4 text-xs">
                <div className="min-w-0 leading-relaxed">
                  <p className="font-medium text-ink break-words" title={paths.join("\n")}>
                    {paths.slice(0, 3).join(", ")}
                    {paths.length > 3 && ` and ${(paths.length - 3).toLocaleString("en")} more`}
                  </p>
                  <p className={state === "failed" ? "text-red-400" : "text-muted"}>{note}</p>
                </div>
                {again && (
                  <button
                    type="button"
                    disabled={running}
                    onClick={() =>
                      token &&
                      void runUpload(projectId, token, Promise.resolve({ files: group, skipped: [] }), {
                        force,
                        keep: items.filter((i) => i.note && i.note !== note),
                      })
                    }
                    className="btn-second text-xs px-3 py-1.5 shrink-0 cursor-pointer disabled:opacity-50"
                  >
                    {again}
                  </button>
                )}
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}

// Stop asking after two minutes even if something still reads as pending. `pending` is all
// chunks minus the finished ones, so a chunk that was lost without a record keeps it above zero
// forever, and "until nothing is pending" would never end.
const MAX_POLLS = 24;
const POLL_MS = 5000;

interface KnowledgeBaseProps {
  projectId: string;
  token: string | null;
  /** Any change of this value loads the list again, for a refresh button outside of this page. */
  refreshKey?: number;
}

export default function KnowledgeBase(props: KnowledgeBaseProps) {
  // Remounted per project, so no document, folder or message of one project shows in another.
  return <ProjectDocuments key={props.projectId} {...props} />;
}

function ProjectDocuments({ projectId, token, refreshKey }: KnowledgeBaseProps) {
  /** null until the first answer: "still loading" and "could not load" are not "no documents". */
  const [documents, setDocuments] = useState<KbDocument[] | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  /** What went wrong with the last click on a document. */
  const [error, setError] = useState<string | null>(null);
  const [polls, setPolls] = useState(0);
  const [folder, setFolder] = useState("");
  const [openId, setOpenId] = useState<string | null>(null);
  const [confirmDelete, setConfirmDelete] = useState<KbDocument | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [retrying, setRetrying] = useState<ReadonlySet<string>>(new Set());
  const listing = useRef(latestRequest());
  const asking = useRef(false);
  const [dragging, setDragging] = useState(false);
  const fileInput = useRef<HTMLInputElement>(null);
  const folderInput = useRef<HTMLInputElement>(null);

  const latest = useSyncExternalStore(subscribe, () => upload, () => null);
  const uploading = latest?.running ?? false;
  const project = `project_id=${encodeURIComponent(projectId)}`;

  // webkitdirectory is not in React's InputHTMLAttributes, and it is the only way to make a
  // file picker choose a folder.
  useEffect(() => {
    folderInput.current?.setAttribute("webkitdirectory", "");
  }, []);

  // The last list asked for is shown: an answer on its way while a document is deleted would
  // bring it back.
  const fetchDocuments = useCallback(
    () => {
      const signal = listing.current.start();
      asking.current = true;
      return kbRequest<{ documents: KbDocument[] }>(
        token,
        `?${project}`,
        { signal },
        "Could not load the documents.",
      ).then((res) => {
        if (signal.aborted) return;
        asking.current = false;
        setLoadError(res.ok ? null : res.error);
        if (res.ok) setDocuments(res.body.documents);
      });
    },
    [project, token],
  );

  // Also when an upload starts or ends, which may happen while this page was not shown.
  useEffect(() => {
    if (projectId && token) void fetchDocuments();
  }, [projectId, token, fetchDocuments, uploading, refreshKey]);

  // Reading happens in the worker, which cannot notify a browser. The effect depends on a
  // *boolean* and not on the documents: depending on the array would run it anew on every
  // answer and start the count at zero again, so the limit would never apply.
  const hasPending = documents?.some((d) => d.pending > 0) ?? false;
  const checking = (hasPending || uploading) && polls < MAX_POLLS;
  useEffect(() => {
    if (!checking) return;
    const id = setInterval(() => {
      const busy = upload?.running;
      setPolls((n) => (busy ? 0 : n + 1));
      if (!asking.current) void fetchDocuments(); // or a slow answer would never be waited for
    }, POLL_MS);
    return () => clearInterval(id);
  }, [checking, fetchDocuments]);

  const checkAgain = () => {
    setPolls(0);
    return fetchDocuments();
  };

  const start = (picking: Promise<Picked>) => {
    if (!projectId || !token) return;
    setPolls(0);
    void runUpload(projectId, token, picking);
  };

  const onPick = (e: React.ChangeEvent<HTMLInputElement>) => {
    start(fromInput(e.target.files));
    // Or choosing the same file once more would not be a change, and nothing would happen.
    e.target.value = "";
  };

  // From the text the backend keeps, not from the file: whoever sees the failure is usually not
  // the person who has the file.
  const handleRetry = async (doc: KbDocument) => {
    setRetrying((now) => new Set(now).add(doc.doc_id));
    const res = await kbRequest(
      token,
      `/${encodeURIComponent(doc.doc_id)}/reingest?${project}`,
      { method: "POST" },
      `Could not read "${doc.title}" again.`,
    );
    setError(res.ok ? null : res.error);
    if (res.ok) await checkAgain();
    setRetrying((now) => new Set([...now].filter((id) => id !== doc.doc_id)));
  };

  const handleDelete = async () => {
    if (!confirmDelete) return;
    setDeleting(true);
    const res = await kbRequest(
      token,
      `/${encodeURIComponent(confirmDelete.doc_id)}?${project}`,
      { method: "DELETE" },
      `Could not delete "${confirmDelete.title}".`,
    );
    setError(res.ok ? null : res.error);
    if (res.ok) await fetchDocuments();
    setDeleting(false);
    setConfirmDelete(null);
  };

  const uploadButtons = (
    <div className="flex items-center gap-2 shrink-0">
      <button
        type="button"
        disabled={uploading}
        onClick={() => fileInput.current?.click()}
        className="btn-accent flex items-center gap-1.5 text-xs px-3.5 py-1.5 cursor-pointer disabled:opacity-50"
      >
        <UploadIcon className="w-3.5 h-3.5" aria-hidden="true" />
        Upload files
      </button>
      <button
        type="button"
        disabled={uploading}
        onClick={() => folderInput.current?.click()}
        className="btn-second flex items-center gap-1.5 text-xs px-3.5 py-1.5 cursor-pointer disabled:opacity-50"
      >
        <FolderUp className="w-3.5 h-3.5" aria-hidden="true" />
        Upload folder
      </button>
    </div>
  );

  const reading = { checking, retrying, onRetry: (doc: KbDocument) => void handleRetry(doc) };
  const problem = error ?? loadError;

  return (
    <div className="space-y-5">
      <input ref={fileInput} type="file" multiple accept={SUPPORTED.join(",")} className="hidden" onChange={onPick} />
      {/* No accept: a folder picker ignores it, and pickFiles sorts out what cannot be read. */}
      <input ref={folderInput} type="file" multiple className="hidden" onChange={onPick} />

      {problem && (
        <div role="alert" className="flex items-start gap-2 text-xs bg-red-500/10 border border-red-500/25 text-red-400 rounded-lg px-3 py-2.5">
          <AlertCircle className="w-4 h-4 shrink-0 mt-px" aria-hidden="true" />
          <span className="leading-relaxed">{problem}</span>
          {!error && (
            <button
              type="button"
              onClick={() => void checkAgain()}
              className="ml-auto shrink-0 font-medium text-ink underline underline-offset-2 cursor-pointer"
            >
              Try again
            </button>
          )}
        </div>
      )}

      {latest && (latest.running || latest.projectId === projectId) && (
        <UploadPanel latest={latest} elsewhere={latest.projectId !== projectId} token={token} />
      )}

      <section
        aria-label="Documents"
        onDragOver={(e) => {
          e.preventDefault();
          if (projectId && !uploading) setDragging(true);
        }}
        onDragLeave={(e) => {
          if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setDragging(false);
        }}
        onDrop={(e) => {
          e.preventDefault();
          setDragging(false);
          if (!uploading) start(fromDrop(e.dataTransfer));
        }}
        // Without a first answer there is only the error above to show.
        hidden={loadError !== null && !documents}
        className={`bg-panel border rounded-xl overflow-hidden transition-colors ${
          dragging ? "border-ink" : "border-line"
        }`}
      >
        {!projectId ? (
          <p className="px-5 py-14 text-center text-xs text-muted">
            No project is selected. Choose or create one at the top, because documents belong to a project.
          </p>
        ) : !documents ? (
          <p className="px-5 py-14 text-center text-xs text-muted">Loading documents…</p>
        ) : documents.length === 0 ? (
          <div className="px-5 py-14 flex flex-col items-center gap-3 text-center">
            <h2 className="text-sm font-semibold text-ink">
              {dragging ? "Let go to upload" : "Add a document your agents should know"}
            </h2>
            <p className="text-xs text-muted max-w-md leading-relaxed">
              Best for what the repository does not say, such as a specification or a decision made
              in a chat. Your agents get the facts found in it.
            </p>
            {uploadButtons}
            <p className="text-xs text-muted leading-relaxed">
              Or drop files or a folder here: Markdown, text, PDF, Word, PowerPoint or Excel.
            </p>
          </div>
        ) : (
          <>
            <div className="px-5 py-3.5 border-b border-line flex flex-wrap items-center justify-between gap-3">
              <div className="min-w-0">
                <h2 className="text-sm font-semibold text-ink">Documents ({documents.length})</h2>
                <p className="text-xs text-muted mt-0.5 leading-relaxed">
                  {dragging
                    ? "Let go to upload."
                    : uploading
                      ? "You can add more when this upload is done."
                      : "Drop files or a folder here to add them. To replace a document, upload the same file or folder again."}
                </p>
              </div>
              {uploadButtons}
            </div>

            <DocumentTree
              documents={documents}
              // Deleting the last document of a folder leaves `folder` at a place that is gone.
              folder={nearestExisting(documents, folder)}
              onNavigate={setFolder}
              onOpen={(id) => {
                setError(null);
                setOpenId(id);
              }}
              onDelete={setConfirmDelete}
              onCheckAgain={() => void checkAgain()}
              {...reading}
            />
          </>
        )}
      </section>

      <DocumentDrawer
        // Remounted per document, so nothing of the last one is left in it.
        key={openId ?? "closed"}
        doc={documents?.find((d) => d.doc_id === openId) ?? null}
        projectId={projectId}
        token={token}
        failure={error}
        onClose={() => setOpenId(null)}
        onSaved={() => void checkAgain()}
        {...reading}
      />

      <ConfirmDialog
        open={confirmDelete !== null}
        onClose={() => setConfirmDelete(null)}
        onConfirm={() => void handleDelete()}
        title="Delete this document?"
        message={`"${confirmDelete?.title}" and the facts that come only from it are removed from memory. Facts that something else says too are kept. You cannot undo this, but you can upload the file again.`}
        confirmLabel="Delete document"
        loading={deleting}
      />
    </div>
  );
}
