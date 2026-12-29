"use client";

import { AlertCircle, Orbit, RefreshCw } from "lucide-react";
import type { Rebuild } from "@/lib/communityRebuild";
import { formatDate } from "@/lib/formatDate";
import type { Community } from "@/types";

interface CommunitiesViewProps {
  projectId: string;
  /** null while the list is not loaded, or could not be. */
  communitiesList: Community[] | null;
  loading: boolean;
  /** The rebuild that is going on, or how the last one ended. */
  rebuild: Rebuild | undefined;
  handleBuildCommunities: () => Promise<void>;
}

export default function CommunitiesView({
  projectId,
  communitiesList,
  loading,
  rebuild,
  handleBuildCommunities,
}: CommunitiesViewProps) {
  const working = rebuild?.phase === "working";
  const lost = rebuild?.phase === "lost";
  const shown = communitiesList ?? []; // also during a rebuild: they stay until the new ones are there

  let text = rebuild?.text;
  if (!text && shown.length === 0) {
    if (communitiesList) text = "No communities yet. Click Rebuild communities to make them from the facts of this project.";
    else if (loading) text = "Loading…";
    else text = "Could not load the communities. Click Refresh at the top to try again.";
  }

  return (
    <div className="bg-panel border border-line rounded-xl overflow-hidden">
      <div className="px-5 py-4 border-b border-line flex flex-col sm:flex-row justify-between items-start sm:items-center gap-3">
        {/* One date for all: a rebuild makes every one of them anew. */}
        <p className="text-xs text-muted leading-relaxed">
          {shown.length > 0
            ? `${shown.length} ${shown.length === 1 ? "community" : "communities"}, built ${formatDate(shown[0].created_at)}`
            : "Made from the facts of this project."}
        </p>

        <button
          type="button"
          onClick={() => void handleBuildCommunities()}
          disabled={working || !projectId}
          className="btn-accent flex items-center gap-1.5 text-xs px-3.5 py-2 shrink-0 cursor-pointer disabled:opacity-50"
        >
          {working || lost ? (
            <RefreshCw
              aria-hidden="true"
              className={`w-3.5 h-3.5 ${working ? "animate-spin motion-reduce:animate-none" : ""}`}
            />
          ) : (
            <Orbit aria-hidden="true" className="w-3.5 h-3.5" />
          )}
          <span>{working ? "Rebuilding…" : lost ? "Check again" : "Rebuild communities"}</span>
        </button>
      </div>

      {/* Always there, so a screen reader hears each change of it. */}
      <div role="status">
        {text && (
          <p
            className={`flex items-start gap-2 px-5 text-xs leading-relaxed ${
              shown.length > 0 ? "py-3 border-b border-line" : "py-14 justify-center"
            } ${rebuild?.phase === "failed" ? "text-red-400" : "text-muted"}`}
          >
            {rebuild?.phase === "failed" && <AlertCircle aria-hidden="true" className="w-4 h-4 shrink-0 mt-px" />}
            <span>
              {text}
              {rebuild?.phase === "failed" && shown.length > 0 && " The ones below are from before."}
            </span>
          </p>
        )}
      </div>

      {shown.length > 0 && (
        <ul className="divide-y divide-line">
          {shown.map((comm) => (
            <li key={comm.uuid} className="px-5 py-4">
              <h2 className="text-sm font-semibold text-ink">{comm.name}</h2>
              <p className="mt-1 max-w-3xl text-pretty text-[0.8125rem] leading-relaxed text-ink-2">
                {comm.summary || <span className="text-muted">No summary.</span>}
              </p>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
