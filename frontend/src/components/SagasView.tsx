"use client";

import { History, RefreshCw } from "lucide-react";
import { formatDate } from "@/lib/formatDate";

interface SagaItem {
  uuid: string;
  name: string;
  /** "project", or "project__agent" for what one agent sent. */
  group_id: string;
  summary: string | null;
  created_at: string | null;
  last_summarized_at: string | null;
  episodes_linked: number;
}

interface SagasViewProps {
  handleRunSagas: () => Promise<void>;
  runningSagas: boolean;
  /** null while the list is not loaded, or could not be. */
  sagasList: SagaItem[] | null;
  loading: boolean;
}

export default function SagasView({
  handleRunSagas,
  runningSagas,
  sagasList,
  loading,
}: SagasViewProps) {
  const sagas = sagasList ?? [];
  const summarized = sagas.filter((saga) => saga.summary).length;
  return (
    <div className="bg-panel border border-line rounded-xl overflow-hidden">
      <div className="px-5 py-4 border-b border-line flex flex-col sm:flex-row justify-between items-start sm:items-center gap-3">
        <p className="text-xs text-muted leading-relaxed">
          {sagas.length > 0
            ? `${summarized} of ${sagas.length} have a summary.`
            : "Made from the sessions and documents of this project."}
        </p>

        <button
          type="button"
          onClick={handleRunSagas}
          disabled={runningSagas || sagas.length === 0}
          className="btn-accent flex items-center gap-1.5 text-xs px-3.5 py-2 shrink-0 cursor-pointer disabled:opacity-50"
        >
          {runningSagas ? (
            <>
              <RefreshCw className="w-3.5 h-3.5 animate-spin motion-reduce:animate-none" />
              <span>Summarizing…</span>
            </>
          ) : (
            <>
              <History className="w-3.5 h-3.5" />
              <span>Summarize sagas</span>
            </>
          )}
        </button>
      </div>

      {sagas.length > 0 ? (
        <ul className="divide-y divide-line">
          {sagas.map((saga) => (
            <li key={saga.uuid} className="px-5 py-4">
              <p className="max-w-3xl text-pretty text-[0.8125rem] leading-relaxed text-ink">
                {saga.summary || (
                  <span className="text-muted">
                    {saga.episodes_linked === 0
                      ? "Nothing to summarize, because it has no episodes."
                      : "No summary yet. Click Summarize sagas to write one."}
                  </span>
                )}
              </p>
              <p className="mt-1.5 flex flex-wrap gap-x-4 gap-y-0.5 text-[0.6875rem] text-muted">
                <span className="break-all">{saga.name.replace(/^doc__/, "Document ")}</span>
                {saga.group_id.includes("__") && <span>What {saga.group_id.split("__")[1]} sent</span>}
                {saga.created_at && <span>Started {formatDate(saga.created_at)}</span>}
                {saga.last_summarized_at && <span>Summarized {formatDate(saga.last_summarized_at)}</span>}
              </p>
            </li>
          ))}
        </ul>
      ) : (
        <div role="status" className="px-5 py-14 text-center text-xs text-muted">
          {sagasList
            ? "No sagas yet. One starts when an agent saves a conversation, or when you add a document."
            : loading
              ? "Loading…"
              : "Could not load the sagas. Click Refresh at the top to try again."}
        </div>
      )}
    </div>
  );
}
