"use client";

import { useCallback, useEffect, useState } from "react";
import { AlertCircle, FileText, Loader2, Pencil, Save, X } from "lucide-react";
import { jwtFetch } from "@/lib/api";

interface DocumentFact {
  uuid: string;
  fact: string;
  name: string;
  valid_at: string | null;
  invalid_at: string | null;
}

interface DocumentDetail {
  doc_id: string;
  title: string;
  filename: string | null;
  chars: number;
  chunks: number;
  uploaded_by: string;
  updated_at: string | null;
  /** The *extracted* text, not the uploaded file — the file is deliberately never stored. */
  text: string;
}

export default function DocumentDrawer({
  docId,
  projectId,
  token,
  onClose,
  onSaved,
}: {
  docId: string | null;
  projectId: string;
  token: string | null;
  onClose: () => void;
  /** Refresh the listing: chunk counts and the updated timestamp both change on a save. */
  onSaved: () => void;
}) {
  const [detail, setDetail] = useState<DocumentDetail | null>(null);
  const [summary, setSummary] = useState<string | null>(null);
  const [facts, setFacts] = useState<DocumentFact[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [tab, setTab] = useState<"facts" | "text">("facts");
  const [draft, setDraft] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  const load = useCallback(async () => {
    if (!docId || !token) return;
    setLoading(true);
    setError(null);
    try {
      const res = await jwtFetch(
        `/kb/documents/${encodeURIComponent(docId)}?project_id=${encodeURIComponent(projectId)}`,
        token,
      );
      const body = await res.json().catch(() => ({}));
      if (res.ok) {
        setDetail(body.document ?? null);
        setSummary(body.summary ?? null);
        setFacts(body.facts ?? []);
      } else {
        setError(body.detail || `Could not load the document (HTTP ${res.status})`);
      }
    } catch {
      setError("Network error loading the document");
    } finally {
      setLoading(false);
    }
  }, [docId, projectId, token]);

  /**
   * Save the corrected text and rebuild this document's memory from it.
   *
   * The text being edited is what the *parser* made of the file, not the file — so this is the
   * only way to fix a PDF whose columns interleaved or a table that lost its header. Uploading
   * the source again reproduces the same mistake, which is why "re-upload it" was never an
   * answer.
   *
   * No file is involved and none is stored: the extracted text is what chunking consumes, so
   * editing it is the whole operation.
   */
  const save = async () => {
    if (!docId || !token || draft === null) return;
    setSaving(true);
    setError(null);
    try {
      const res = await jwtFetch(`/kb/documents/${encodeURIComponent(docId)}`, token, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ project_id: projectId, text: draft }),
      });
      const body = await res.json().catch(() => ({}));
      if (res.ok) {
        setDraft(null);
        await load();
        onSaved();
      } else {
        setError(body.detail || `Could not save (HTTP ${res.status})`);
      }
    } catch {
      setError("Network error while saving");
    } finally {
      setSaving(false);
    }
  };

  // No reset of detail/summary/facts/tab here on purpose: the parent gives this component a
  // `key` of the document id, so opening a different document remounts it and every piece of
  // state starts fresh by construction. Clearing them by hand in an effect would leave the
  // previous document's text under the new title for as long as the request took — reading as
  // the wrong content rather than as loading — and would take three setState calls to avoid
  // what a key already guarantees.
  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  if (!docId) return null;

  return (
    <div className="fixed inset-0 z-50 flex justify-end animate-fade-in motion-reduce:animate-none">
      <button
        type="button"
        aria-label="Close document drawer"
        onClick={onClose}
        className="absolute inset-0 bg-black/55 cursor-default"
      />
      <aside className="relative w-full max-w-2xl h-full bg-panel shadow-2xl border-l border-line flex flex-col">
        <header className="px-5 py-3.5 border-b border-line flex items-start justify-between gap-4 shrink-0">
          <div className="min-w-0">
            <h3 className="font-semibold text-sm text-ink truncate">
              {detail?.title ?? docId}
            </h3>
            <p className="text-[11px] text-muted font-mono truncate mt-0.5">
              {detail
                ? `${docId} · ${detail.chunks} chunk(s) · uploaded by ${detail.uploaded_by}`
                : docId}
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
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
              ["facts", `What memory took from it${facts.length ? ` (${facts.length})` : ""}`],
              ["text", "Extracted text"],
            ] as const
          ).map(([key, label]) => (
            <button
              key={key}
              type="button"
              onClick={() => setTab(key)}
              className={`text-xs font-medium rounded-lg px-3 py-1.5 transition-colors cursor-pointer ${
                tab === key
                  ? "bg-panel-3 text-ink border border-line-strong"
                  : "text-muted hover:text-ink hover:bg-panel-2 border border-transparent"
              }`}
            >
              {label}
            </button>
          ))}
        </div>

        <div className="flex-1 overflow-y-auto px-5 py-4 space-y-4">
          {loading && (
            <div className="flex items-center gap-2 text-xs text-muted">
              <Loader2 className="w-3.5 h-3.5 animate-spin motion-reduce:animate-none" />
              Loading…
            </div>
          )}

          {error && (
            <div role="alert" className="flex items-start gap-2 text-xs bg-red-500/10 border border-red-500/25 text-red-400 rounded-lg px-3 py-2.5">
              <AlertCircle className="w-4 h-4 shrink-0 mt-px" />
              <span className="leading-relaxed">{error}</span>
            </div>
          )}

          {!loading && !error && tab === "facts" && (
            <>
              {summary && (
                <div className="bg-panel-2 border border-line rounded-lg p-3.5 space-y-1">
                  <div className="text-[11px] font-medium text-muted">Summary</div>
                  <p className="text-xs text-ink-2 leading-relaxed">{summary}</p>
                </div>
              )}

              {facts.length === 0 ? (
                <div className="text-center py-12">
                  <FileText className="w-6 h-6 text-faint mx-auto mb-2" aria-hidden="true" />
                  <p className="text-xs text-muted max-w-sm mx-auto leading-relaxed">
                    No facts from this document yet. Either its chunks are still being
                    ingested, extraction found nothing to state, or the graph could not be
                    read just now.
                  </p>
                </div>
              ) : (
                <ul className="space-y-2">
                  {facts.map((fact) => (
                    <li
                      key={fact.uuid}
                      className="border border-line rounded-lg px-3.5 py-2.5 bg-panel-2/50"
                    >
                      <p className="text-xs text-ink-2 leading-relaxed">{fact.fact}</p>
                      {fact.invalid_at && (
                        <span className="inline-block mt-1.5 text-[10px] bg-panel-3 text-muted rounded px-1.5 py-0.5">
                          superseded
                        </span>
                      )}
                    </li>
                  ))}
                </ul>
              )}

              <p className="text-[11px] text-muted leading-relaxed border-t border-line pt-3">
                These are the facts an agent can be given from this document. If they read
                wrongly, the document was misunderstood — and an agent will answer with its
                authority. Re-upload a corrected version to replace them.
              </p>
            </>
          )}

          {!loading && !error && tab === "text" && detail && (
            <>
              <div className="flex items-center justify-between gap-3">
                <p className="text-[11px] text-muted leading-relaxed">
                  The text extracted at upload, not the original file — the file itself is
                  deliberately not stored. If this looks wrong, the parser misread the document
                  and every fact above was built from what you see here.
                </p>
                {draft === null ? (
                  <button
                    type="button"
                    onClick={() => setDraft(detail.text)}
                    className="btn-second flex items-center gap-1.5 text-xs px-3 py-1.5 cursor-pointer shrink-0"
                  >
                    <Pencil className="w-3.5 h-3.5" />
                    <span>Edit</span>
                  </button>
                ) : (
                  <div className="flex items-center gap-2 shrink-0">
                    <button
                      type="button"
                      onClick={() => setDraft(null)}
                      disabled={saving}
                      className="text-xs font-medium text-muted hover:text-ink px-2 py-1.5 transition-colors cursor-pointer disabled:opacity-50"
                    >
                      Cancel
                    </button>
                    <button
                      type="button"
                      onClick={() => void save()}
                      disabled={saving || draft.trim() === detail.text.trim()}
                      className="btn-accent flex items-center gap-1.5 text-xs px-3 py-1.5 cursor-pointer disabled:opacity-40"
                    >
                      {saving ? (
                        <Loader2 className="w-3.5 h-3.5 animate-spin motion-reduce:animate-none" />
                      ) : (
                        <Save className="w-3.5 h-3.5" />
                      )}
                      <span>Save and rebuild</span>
                    </button>
                  </div>
                )}
              </div>

              {draft === null ? (
                <pre className="text-[11px] text-ink-2 leading-relaxed whitespace-pre-wrap break-words font-mono bg-canvas border border-line rounded-lg p-4">
                  {detail.text}
                </pre>
              ) : (
                <>
                  <textarea
                    aria-label="Extracted document text"
                    value={draft}
                    onChange={(e) => setDraft(e.target.value)}
                    spellCheck={false}
                    className="w-full min-h-[22rem] text-[11px] text-ink-2 leading-relaxed font-mono bg-canvas border border-line focus:border-line-strong rounded-lg p-4 resize-y"
                  />
                  <p className="text-[11px] text-amber-300 bg-amber-500/10 border border-amber-500/25 rounded-lg px-3 py-2.5 leading-relaxed">
                    Saving removes every fact currently extracted from this document and
                    rebuilds them from this text — roughly {detail.chunks} LLM extraction
                    {detail.chunks === 1 ? " pass" : " passes"} on the shared worker. Re-uploading
                    the original file afterwards would discard what you write here; the upload
                    page warns before it does.
                  </p>
                </>
              )}
            </>
          )}
        </div>
      </aside>
    </div>
  );
}
