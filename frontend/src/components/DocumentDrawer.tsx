"use client";

import { useCallback, useEffect, useState, type ComponentProps } from "react";
import { AlertCircle, Loader2, X } from "lucide-react";
import { useLayer } from "@/hooks/useLayer";
import { endedAt } from "@/lib/factDates";
import { formatDate } from "@/lib/formatDate";
import { kbRequest } from "@/lib/kb";
import ConfirmDialog from "./ConfirmDialog";
import { ReadingStatus } from "./DocumentTree";

interface DocumentFact {
  uuid: string;
  fact: string;
  invalid_at: string | null;
}

interface DocumentContent {
  /** The text taken out of the file. The file itself is never stored. */
  document: { text: string };
  summary: string | null;
  facts: DocumentFact[];
}

// Texts that were changed and not saved. The Back button and a change of the project take the drawer
// away without a question, and the text is there again when the document is opened.
const unsaved = new Map<string, string>();

type Reading = ComponentProps<typeof ReadingStatus>;

export default function DocumentDrawer({
  doc,
  projectId,
  token,
  failure,
  onClose,
  onSaved,
  ...reading
}: Omit<Reading, "doc"> & {
  doc: Reading["doc"] | null;
  projectId: string;
  token: string | null;
  /** Why "Read again" did not work; the page that knows it is covered by this drawer. */
  failure: string | null;
  onClose: () => void;
  /** Load the list again: a save changes the date and starts the reading anew. */
  onSaved: () => void;
}) {
  const [content, setContent] = useState<DocumentContent | null>(null);
  const [error, setError] = useState<string | null>(null);
  const place = `${projectId}/${doc?.doc_id}`;
  /** The text while it is corrected, null otherwise. */
  const [draft, setDraft] = useState<string | null>(() => unsaved.get(place) ?? null);
  const [tab, setTab] = useState<"facts" | "text">(draft === null ? "facts" : "text");
  const [saving, setSaving] = useState(false);
  /** What the person wanted to leave when they were asked about their unsaved text. */
  const [leaving, setLeaving] = useState<"edit" | "drawer" | null>(null);

  const docId = doc?.doc_id;
  const path = `/${encodeURIComponent(docId ?? "")}`;
  const load = useCallback(
    () =>
      kbRequest<DocumentContent>(
        token,
        `${path}?project_id=${encodeURIComponent(projectId)}`,
        {},
        "Could not load this document.",
      ).then((res) => {
        if (res.ok) setContent(res.body);
        setError(res.ok ? null : res.error);
      }),
    [path, projectId, token],
  );

  // Once more when the reading is over, because that is when the facts are complete.
  const beingRead = (doc?.pending ?? 0) > 0;
  useEffect(() => {
    if (docId) void load();
  }, [docId, load, beingRead]);

  const stopEditing = () => {
    unsaved.delete(place);
    setDraft(null);
  };

  /**
   * Save the corrected text and rebuild the facts from it.
   *
   * What is edited is what the *parser* made of the file. That is the only way to repair a PDF
   * whose columns ran into each other: uploading the file again repeats the same mistake.
   */
  const save = async () => {
    setSaving(true);
    const res = await kbRequest(
      token,
      path,
      {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ project_id: projectId, text: draft }),
      },
      "Could not save your changes.",
    );
    if (res.ok) {
      setContent((c) => c && { ...c, document: { text: draft! } });
      setError(null);
      stopEditing();
      onSaved();
    } else {
      setError(res.error);
    }
    setSaving(false);
  };

  const text = content?.document.text ?? "";
  const changed = draft !== null && draft.trim() !== text.trim();

  // A reload or a closed tab would throw the text away without a word.
  useEffect(() => {
    if (!changed) return;
    const askFirst = (e: BeforeUnloadEvent) => e.preventDefault();
    window.addEventListener("beforeunload", askFirst);
    return () => window.removeEventListener("beforeunload", askFirst);
  }, [changed]);

  const leave = (what: "edit" | "drawer") => {
    if (saving) return;
    if (changed) setLeaving(what);
    else {
      stopEditing(); // also for text that was typed and taken back
      if (what === "drawer") onClose();
    }
  };

  const box = useLayer(Boolean(docId), () => leave("drawer"));

  if (!doc) return null;

  const problem = error ?? failure;
  const correct = () => {
    setTab("text");
    setDraft(text);
  };

  return (
    <div
      ref={box}
      role="dialog"
      aria-modal="true"
      aria-labelledby="document-title"
      className="fixed inset-0 z-50 flex justify-end animate-fade-in motion-reduce:animate-none"
    >
      <button
        type="button"
        aria-label="Close document"
        onClick={() => leave("drawer")}
        className="absolute inset-0 bg-black/55 cursor-default"
      />
      <aside className="relative w-full max-w-2xl h-full bg-panel shadow-2xl border-l border-line flex flex-col">
        <header className="px-5 py-3.5 border-b border-line flex items-start justify-between gap-4 shrink-0">
          <div className="min-w-0 text-xs space-y-1.5">
            <h2 id="document-title" className="font-semibold text-sm text-ink break-words">
              {doc.title}
            </h2>
            <p className="text-muted break-words" title={`Document id: ${doc.doc_id}`}>
              {doc.filename && doc.filename !== doc.title && `${doc.filename} · `}
              Updated {formatDate(doc.updated_at)} by {doc.uploaded_by}
            </p>
            {(doc.failed > 0 || doc.pending > 0) && <ReadingStatus doc={doc} {...reading} />}
          </div>
          <button
            type="button"
            data-focus
            onClick={() => leave("drawer")}
            aria-label="Close document"
            className="p-1.5 hover:bg-panel-3 rounded-md text-muted hover:text-ink transition-colors cursor-pointer shrink-0"
            title="Close (Esc)"
          >
            <X className="w-4 h-4" />
          </button>
        </header>

        <div className="px-5 pt-3.5 flex gap-1 shrink-0">
          {(
            [
              ["facts", content?.facts.length ? `Facts (${content.facts.length})` : "Facts"],
              ["text", "Text"],
            ] as const
          ).map(([key, label]) => (
            <button
              key={key}
              type="button"
              aria-pressed={tab === key}
              onClick={() => setTab(key)}
              className={`text-xs font-medium rounded-lg px-3 py-1.5 transition-colors cursor-pointer border ${
                tab === key
                  ? "bg-panel-3 text-ink border-line-strong"
                  : "text-muted hover:text-ink hover:bg-panel-2 border-transparent"
              }`}
            >
              {label}
            </button>
          ))}
        </div>

        <div className="flex-1 overflow-y-auto px-5 py-4 space-y-4 text-xs leading-relaxed">
          {problem && (
            <div role="alert" className="flex items-start gap-2 bg-red-500/10 border border-red-500/25 text-red-400 rounded-lg px-3 py-2.5">
              <AlertCircle className="w-4 h-4 shrink-0 mt-px" aria-hidden="true" />
              <span>{problem}</span>
              {!content && (
                <button
                  type="button"
                  onClick={() => void load()}
                  className="ml-auto shrink-0 font-medium text-ink underline underline-offset-2 cursor-pointer"
                >
                  Try again
                </button>
              )}
            </div>
          )}

          {!content && !error && <p className="text-muted">Loading…</p>}

          {content && tab === "facts" && (
            <>
              {content.summary && (
                <div>
                  <h3 className="font-medium text-muted">Summary</h3>
                  <p className="text-ink-2">{content.summary}</p>
                </div>
              )}

              {content.facts.length === 0 ? (
                <p className="text-ink-2">
                  {beingRead
                    ? "No facts yet. They appear here once the document has been read."
                    : "No facts to show. Either none were found in the text, or memory did not answer just now. Open the document again in a moment to be sure."}
                </p>
              ) : (
                <>
                  <ul className="space-y-2">
                    {content.facts.map((fact) => (
                      <li key={fact.uuid} className="border border-line rounded-lg px-3.5 py-2.5 bg-panel-2/50">
                        <p className={endedAt(fact) ? "text-muted" : "text-ink"}>{fact.fact}</p>
                        {endedAt(fact) && (
                          <p className="text-muted mt-1">No longer true since {formatDate(endedAt(fact))}</p>
                        )}
                      </li>
                    ))}
                  </ul>
                  <p className="text-muted border-t border-line pt-3">
                    This is what your agents know from the document. If a fact is wrong,{" "}
                    <button
                      type="button"
                      onClick={correct}
                      className="font-medium text-ink underline underline-offset-2 cursor-pointer"
                    >
                      correct the text
                    </button>{" "}
                    it was taken from.
                  </p>
                </>
              )}
            </>
          )}

          {content && tab === "text" && (
            <>
              <div className="flex items-start justify-between gap-3">
                <p className="text-muted">
                  {draft === null
                    ? `This text was taken out of the file, and the facts come from it. The file itself is not kept. ${doc.chars.toLocaleString("en")} characters, read in ${doc.chunks} part${doc.chunks === 1 ? "" : "s"}.`
                    : "When you save, the parts you changed are read again and their facts are replaced. If you upload the file again later, you are asked before it replaces your text."}
                </p>
                {draft === null ? (
                  <button
                    type="button"
                    onClick={correct}
                    className="btn-second px-3 py-1.5 cursor-pointer shrink-0"
                  >
                    Edit text
                  </button>
                ) : (
                  <div className="flex items-center gap-2 shrink-0">
                    <button
                      type="button"
                      onClick={() => leave("edit")}
                      disabled={saving}
                      className="btn-second px-3 py-1.5 cursor-pointer disabled:opacity-50"
                    >
                      Cancel
                    </button>
                    <button
                      type="button"
                      onClick={() => void save()}
                      disabled={saving || !changed}
                      className="btn-accent flex items-center gap-1.5 px-3 py-1.5 cursor-pointer disabled:opacity-40"
                    >
                      {saving && (
                        <Loader2 aria-hidden="true" className="w-3.5 h-3.5 animate-spin motion-reduce:animate-none" />
                      )}
                      Save
                    </button>
                  </div>
                )}
              </div>

              {draft === null ? (
                <div className="text-ink-2 whitespace-pre-wrap break-words bg-canvas border border-line rounded-lg p-4">
                  {text}
                </div>
              ) : (
                <textarea
                  autoFocus
                  aria-label="Text of the document"
                  value={draft}
                  onChange={(e) => {
                    setDraft(e.target.value);
                    unsaved.set(place, e.target.value);
                  }}
                  readOnly={saving}
                  className="w-full min-h-[60vh] text-ink-2 bg-canvas border border-line focus:border-line-strong rounded-lg p-4 resize-y"
                />
              )}
            </>
          )}
        </div>
      </aside>

      <ConfirmDialog
        open={leaving !== null}
        onClose={() => setLeaving(null)}
        onConfirm={() => {
          stopEditing();
          setLeaving(null);
          if (leaving === "drawer") onClose();
        }}
        title="Discard your changes?"
        message="The text you changed is not saved yet."
        confirmLabel="Discard changes"
        cancelLabel="Keep editing"
      />
    </div>
  );
}
