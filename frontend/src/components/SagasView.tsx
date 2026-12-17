"use client";

import { History, RefreshCw } from "lucide-react";

interface SagaItem {
  uuid: string;
  name: string;
  summary: string | null;
  created_at: string;
  last_summarized_at: string | null;
}

interface SagasViewProps {
  projectId: string;
  handleRunSagas: () => Promise<void>;
  runningSagas: boolean;
  sagasList: SagaItem[];
}

export default function SagasView({
  handleRunSagas,
  runningSagas,
  sagasList,
}: SagasViewProps) {
  return (
    <div className="bg-panel border border-line rounded-xl overflow-hidden">
      <div className="px-5 py-4 border-b border-line flex flex-col sm:flex-row justify-between items-start sm:items-center gap-3">
        <div>
          <h2 className="text-sm font-semibold text-ink">Sagas</h2>
          <p className="text-xs text-muted mt-0.5">
            Rolling session summaries built from grouped episodes.
          </p>
        </div>

        <button
          type="button"
          onClick={handleRunSagas}
          disabled={runningSagas}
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
              <span>Run summarization</span>
            </>
          )}
        </button>
      </div>

      {sagasList.length > 0 ? (
        <ul className="divide-y divide-line">
          {sagasList.map((saga) => (
            <li
              key={saga.uuid}
              className="px-5 py-4 space-y-2.5 hover:bg-panel-2/60 transition-colors"
            >
              <div className="flex items-center justify-between flex-wrap gap-2">
                <span className="text-xs font-semibold text-ink">{saga.name}</span>
                <span className="text-[11px] text-muted font-mono">{saga.uuid}</span>
              </div>
              <div className="bg-panel-2 border border-line rounded-lg p-3 text-xs text-ink-2 leading-relaxed">
                {saga.summary || (
                  <span className="text-muted">
                    Not summarized yet. Run summarization above to generate a rolling summary.
                  </span>
                )}
              </div>
              <div className="flex items-center justify-between flex-wrap gap-2 text-[11px] text-muted">
                <span>Created {new Date(saga.created_at).toLocaleString()}</span>
                <span>
                  Last summarized:{" "}
                  {saga.last_summarized_at
                    ? new Date(saga.last_summarized_at).toLocaleString()
                    : "Never"}
                </span>
              </div>
            </li>
          ))}
        </ul>
      ) : (
        <div className="px-5 py-14 text-center text-xs text-muted">
          No sagas found for this project. Ingest episodes with a session identifier to create one.
        </div>
      )}
    </div>
  );
}
