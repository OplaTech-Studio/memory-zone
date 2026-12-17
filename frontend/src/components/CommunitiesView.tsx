"use client";

import { Orbit, RefreshCw } from "lucide-react";

interface CommunityItem {
  uuid: string;
  name: string;
  summary: string | null;
  created_at: string;
}

interface CommunitiesViewProps {
  handleBuildCommunities: () => Promise<void>;
  buildingCommunities: boolean;
  communitiesList: CommunityItem[];
}

export default function CommunitiesView({
  handleBuildCommunities,
  buildingCommunities,
  communitiesList,
}: CommunitiesViewProps) {
  return (
    <div className="bg-panel border border-line rounded-xl overflow-hidden">
      <div className="px-5 py-4 border-b border-line flex flex-col sm:flex-row justify-between items-start sm:items-center gap-3">
        <div>
          <h2 className="text-sm font-semibold text-ink">Communities</h2>
          <p className="text-xs text-muted mt-0.5">
            Entity clusters grouped by label propagation with high-level summaries.
          </p>
        </div>

        <button
          type="button"
          onClick={handleBuildCommunities}
          disabled={buildingCommunities}
          className="btn-accent flex items-center gap-1.5 text-xs px-3.5 py-2 shrink-0 cursor-pointer disabled:opacity-50"
        >
          {buildingCommunities ? (
            <>
              <RefreshCw className="w-3.5 h-3.5 animate-spin motion-reduce:animate-none" />
              <span>Clustering…</span>
            </>
          ) : (
            <>
              <Orbit className="w-3.5 h-3.5" />
              <span>Rebuild communities</span>
            </>
          )}
        </button>
      </div>

      {communitiesList.length > 0 ? (
        <ul className="divide-y divide-line">
          {communitiesList.map((comm) => (
            <li
              key={comm.uuid}
              className="px-5 py-4 space-y-2.5 hover:bg-panel-2/60 transition-colors"
            >
              <div className="flex items-center justify-between flex-wrap gap-2">
                <span className="text-xs font-semibold text-ink">{comm.name}</span>
                <span className="text-[11px] text-muted font-mono">{comm.uuid}</span>
              </div>
              <div className="bg-panel-2 border border-line rounded-lg p-3 text-xs text-ink-2 leading-relaxed">
                {comm.summary || (
                  <span className="text-muted">No summary available.</span>
                )}
              </div>
              <div className="text-[11px] text-muted">
                Built {new Date(comm.created_at).toLocaleString()}
              </div>
            </li>
          ))}
        </ul>
      ) : (
        <div className="px-5 py-14 text-center text-xs text-muted">
          No communities computed yet. Click Rebuild communities to cluster this project.
        </div>
      )}
    </div>
  );
}
