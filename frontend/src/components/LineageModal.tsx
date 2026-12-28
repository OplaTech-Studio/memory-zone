"use client";

import { X } from "lucide-react";

import { NoLongerTrue } from "@/components/FactLedger";
import { EpisodeEntry } from "@/components/RawEpisodes";
import type { FactEnd } from "@/lib/factDates";
import type { Episode } from "@/types";

interface LineageData {
  edge: FactEnd & {
    source_node_name?: string;
    target_node_name?: string;
    name: string;
    fact: string;
  };
  episodes: Episode[];
}

interface LineageModalProps {
  lineageData: LineageData | null;
  setLineageData: (v: LineageData | null) => void;
}

export default function LineageModal({ lineageData, setLineageData }: LineageModalProps) {
  if (!lineageData) return null;
  const { edge, episodes } = lineageData;

  return (
    // showModal puts it above a graph that fills the whole screen, which no z-index does.
    <dialog
      ref={(el) => {
        if (el && !el.open) el.showModal();
      }}
      onClose={() => setLineageData(null)}
      onClick={(e) => {
        if (e.target === e.currentTarget) e.currentTarget.close();
      }}
      aria-labelledby="lineage-modal-title"
      className="m-auto w-[calc(100%-2rem)] max-w-2xl max-h-[85vh] bg-panel text-ink rounded-xl shadow-2xl border border-line-strong backdrop:bg-black/60 animate-fade-in motion-reduce:animate-none"
    >
      <div className="flex flex-col max-h-[85vh]">
        <div className="flex justify-between items-center px-5 py-3.5 border-b border-line">
          <h2 id="lineage-modal-title" className="text-sm font-semibold">
            Where this fact comes from
          </h2>
          <button
            type="button"
            onClick={(e) => e.currentTarget.closest("dialog")?.close()}
            aria-label="Close"
            className="p-1.5 -mr-1.5 hover:bg-panel-3 rounded-md text-muted hover:text-ink transition-colors cursor-pointer"
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        <div className="p-5 space-y-5 overflow-y-auto">
          <div className="space-y-1.5">
            <p className="text-base font-medium leading-relaxed break-words">{edge.fact}</p>
            <NoLongerTrue fact={edge} />
            <p className="text-xs text-muted">
              {[edge.source_node_name, edge.name, edge.target_node_name].filter(Boolean).join(" · ")}
            </p>
          </div>

          {episodes?.length > 0 ? (
            <section className="space-y-2.5">
              <h3 className="text-xs text-muted">
                Taken from {episodes.length === 1 ? "this episode" : `these ${episodes.length} episodes`}, word
                for word
              </h3>
              {episodes.map((ep) => (
                <div key={ep.uuid} className="bg-panel-2 border border-line rounded-lg p-3.5">
                  <EpisodeEntry episode={ep} />
                </div>
              ))}
            </section>
          ) : (
            <p className="text-sm text-muted leading-relaxed">
              No episode belongs to this fact. It was stored directly, or the episode was deleted.
            </p>
          )}
        </div>
      </div>
    </dialog>
  );
}
