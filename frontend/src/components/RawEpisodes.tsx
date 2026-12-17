"use client";

import { Trash2, FileText } from "lucide-react";

import type { Episode } from "@/types";

interface RawEpisodesProps {
  episodes: Episode[];
  handleDeleteEpisode: (uuid: string) => Promise<void>;
}

export default function RawEpisodes({
  episodes,
  handleDeleteEpisode,
}: RawEpisodesProps) {
  return (
    <div className="bg-panel border border-line rounded-xl overflow-hidden">
      <div className="px-5 py-4 border-b border-line">
        <h2 className="text-sm font-semibold text-ink">Source episodes</h2>
        <p className="text-xs text-muted mt-0.5">
          Raw ingested logs. Deleting an episode cascades to facts derived exclusively from it.
        </p>
      </div>

      {episodes.length > 0 ? (
        <ul className="divide-y divide-line">
          {episodes.map((ep) => (
            <li
              key={ep.uuid}
              className="px-5 py-4 flex justify-between items-start gap-4 hover:bg-panel-2/60 transition-colors"
            >
              <div className="space-y-1.5 min-w-0">
                <div className="flex items-center gap-2.5 flex-wrap text-xs">
                  <span className="px-1.5 py-0.5 bg-panel-3 border border-line rounded font-mono text-[11px] text-ink-2">
                    {ep.uuid.substring(0, 8)}
                  </span>
                  <span className="font-medium text-ink">{ep.name}</span>
                  <span className="text-muted">
                    {new Date(ep.created_at).toLocaleString()}
                  </span>
                </div>
                <p className="text-xs text-ink-2 leading-relaxed">{ep.content}</p>
                <p className="text-[11px] text-muted">
                  Source: <span className="text-ink-2">{ep.source_description}</span>
                </p>
              </div>

              <button
                type="button"
                onClick={() => handleDeleteEpisode(ep.uuid)}
                className="p-1.5 text-muted hover:text-red-400 hover:bg-red-500/10 rounded-md transition-colors cursor-pointer shrink-0"
                title="Delete episode and derived facts"
                aria-label={`Delete episode ${ep.name}`}
              >
                <Trash2 className="w-4 h-4" />
              </button>
            </li>
          ))}
        </ul>
      ) : (
        <div className="py-14 flex flex-col items-center justify-center text-center">
          <FileText className="w-6 h-6 text-faint mb-2" aria-hidden="true" />
          <p className="text-xs text-muted">No episodes recorded yet.</p>
        </div>
      )}
    </div>
  );
}
