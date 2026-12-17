"use client";

import { useEffect } from "react";
import { X } from "lucide-react";

interface Episode {
  uuid: string;
  created_at: string;
  content: string;
  source_description: string;
}

interface LineageData {
  edge: {
    source_node_name: string;
    target_node_name: string;
    name: string;
    fact: string;
  };
  episodes: Episode[];
}

interface LineageModalProps {
  lineageData: LineageData | null;
  setLineageData: (v: LineageData | null) => void;
}

export default function LineageModal({
  lineageData,
  setLineageData,
}: LineageModalProps) {
  useEffect(() => {
    if (!lineageData) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setLineageData(null);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [lineageData, setLineageData]);

  if (!lineageData) return null;

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby="lineage-modal-title"
      className="fixed inset-0 flex items-center justify-center p-4 z-50 animate-fade-in motion-reduce:animate-none"
    >
      <button
        type="button"
        aria-label="Close lineage dialog"
        onClick={() => setLineageData(null)}
        className="fixed inset-0 bg-black/60 cursor-default"
      />
      <div className="relative z-10 bg-panel rounded-xl w-full max-w-2xl p-5 shadow-2xl border border-line-strong flex flex-col max-h-[85vh]">
        <div className="flex justify-between items-center pb-3.5 border-b border-line mb-4">
          <h2 id="lineage-modal-title" className="text-sm font-semibold text-ink">
            Fact lineage
          </h2>
          <button
            type="button"
            onClick={() => setLineageData(null)}
            aria-label="Close"
            className="p-1 hover:bg-panel-3 rounded-md text-muted hover:text-ink transition-colors cursor-pointer"
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        <div className="space-y-4 overflow-y-auto pr-1">
          <div className="bg-panel-2 border border-line rounded-lg p-3.5 space-y-1.5 text-xs">
            <span className="text-[11px] font-medium text-muted block">
              Extracted relationship
            </span>
            <div className="text-sm font-semibold text-ink flex items-center flex-wrap gap-2">
              <span>{lineageData.edge.source_node_name}</span>
              <span className="px-2 py-0.5 bg-panel-3 border border-line-strong text-ink-2 font-mono text-[11px] rounded">
                {lineageData.edge.name}
              </span>
              <span>{lineageData.edge.target_node_name}</span>
            </div>
            <p className="text-ink-2 leading-relaxed pt-0.5">
              {lineageData.edge.fact}
            </p>
          </div>

          <div className="space-y-2.5">
            <h3 className="text-xs font-medium text-muted">
              Derived from episodes
            </h3>

            {lineageData.episodes && lineageData.episodes.length > 0 ? (
              lineageData.episodes.map((ep, idx) => (
                <div
                  key={ep.uuid}
                  className="bg-panel-2 border border-line rounded-lg p-3.5 text-xs space-y-2"
                >
                  <div className="flex justify-between text-[11px] text-muted flex-wrap gap-1">
                    <span className="font-mono text-ink-2">
                      Episode {idx + 1} · {ep.uuid.substring(0, 8)}
                    </span>
                    <span>{new Date(ep.created_at).toLocaleString()}</span>
                  </div>
                  <p className="text-ink-2 leading-relaxed bg-canvas border border-line rounded-md p-2.5">
                    {ep.content}
                  </p>
                  <div className="text-[11px] text-muted">
                    Source: <span className="text-ink-2">{ep.source_description}</span>
                  </div>
                </div>
              ))
            ) : (
              <p className="text-xs text-muted text-center py-6">
                No source episodes linked (this fact was manually injected or its lineage was deleted).
              </p>
            )}
          </div>
        </div>

        <div className="flex justify-end pt-4 border-t border-line mt-4">
          <button
            type="button"
            onClick={() => setLineageData(null)}
            className="btn-second px-4 py-1.5 text-xs cursor-pointer"
          >
            Close
          </button>
        </div>
      </div>
    </div>
  );
}
