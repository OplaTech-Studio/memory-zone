"use client";

import { useState } from "react";
import { Trash2 } from "lucide-react";

import ConfirmDialog from "@/components/ConfirmDialog";
import { NothingToShow } from "@/components/FactLedger";
import { formatDate } from "@/lib/formatDate";
import type { Episode } from "@/types";

interface RawEpisodesProps {
  episodes: Episode[];
  /** Returns whether it was done. */
  handleDeleteEpisode: (uuid: string) => Promise<boolean>;
  /** How many the project has; there may be more than are loaded. */
  total?: number;
  /** Loads the next older ones; not there when all are. */
  loadOlder?: () => Promise<void>;
  loading?: boolean;
  failed?: boolean;
}

/** Who sent an episode and when, and its words with their line breaks. */
export function EpisodeEntry({ episode }: { episode: Episode }) {
  const [open, setOpen] = useState(false);
  const long = episode.content.length > 900 || episode.content.split("\n").length > 8;
  return (
    <div className="w-full min-w-0 max-w-3xl space-y-1.5">
      <p className="text-xs text-muted break-words">
        <span title={episode.source_description}>{episode.name}</span> ·{" "}
        <span title={`Episode ${episode.uuid}`}>{formatDate(episode.created_at)}</span>
      </p>
      <p
        className={`text-sm text-ink leading-relaxed whitespace-pre-wrap break-words ${
          long && !open ? "line-clamp-8" : ""
        }`}
      >
        {episode.content}
      </p>
      {long && (
        <button
          type="button"
          aria-expanded={open}
          onClick={() => setOpen(!open)}
          className="text-xs text-ink-2 hover:text-ink underline underline-offset-2 decoration-line-strong cursor-pointer"
        >
          {open ? "Show less" : "Show the whole episode"}
        </button>
      )}
    </div>
  );
}

export default function RawEpisodes({
  episodes,
  handleDeleteEpisode,
  total = 0,
  loadOlder,
  loading,
  failed,
}: RawEpisodesProps) {
  const [deleting, setDeleting] = useState<Episode | null>(null);
  const [busy, setBusy] = useState(false);
  const [loadingOlder, setLoadingOlder] = useState(false);

  return (
    <div className="bg-panel border border-line rounded-xl overflow-hidden">
      {episodes.length > 0 ? (
        <>
          <p className="px-5 py-3 border-b border-line text-xs text-muted leading-relaxed">
            {episodes.length.toLocaleString("en")}
            {loadOlder && total > episodes.length && ` of ${total.toLocaleString("en")}`}{" "}
            {episodes.length === 1 && !loadOlder ? "episode" : "episodes"}, newest first. Facts are taken from what is
            said in them.
          </p>
          <ul className="divide-y divide-line">
            {episodes.map((ep) => (
              <li
                key={ep.uuid}
                className="px-5 py-4 flex flex-col sm:flex-row sm:justify-between items-start gap-x-4 gap-y-2 hover:bg-panel-2/60 transition-colors"
              >
                <EpisodeEntry episode={ep} />
                <button
                  type="button"
                  onClick={() => setDeleting(ep)}
                  aria-label={`Delete episode ${ep.name}, ${formatDate(ep.created_at)}`}
                  className="inline-flex items-center gap-1.5 -ml-2 sm:ml-0 sm:-mr-2 sm:-mt-1.5 px-2 py-1.5 rounded-md text-xs text-muted hover:text-red-400 hover:bg-red-500/10 transition-colors cursor-pointer shrink-0"
                >
                  <Trash2 aria-hidden="true" className="w-3.5 h-3.5" />
                  Delete
                </button>
              </li>
            ))}
            {loadOlder && (
              <li className="px-5 py-3.5 text-center">
                <button
                  type="button"
                  disabled={loadingOlder}
                  onClick={async () => {
                    setLoadingOlder(true);
                    await loadOlder();
                    setLoadingOlder(false);
                  }}
                  className="btn-second px-3.5 py-1.5 text-xs cursor-pointer disabled:opacity-50"
                >
                  {loadingOlder ? "Loading…" : "Show older episodes"}
                </button>
              </li>
            )}
          </ul>
        </>
      ) : (
        <NothingToShow what="episodes" loading={loading} failed={failed} />
      )}

      <ConfirmDialog
        open={deleting !== null}
        onClose={() => setDeleting(null)}
        onConfirm={async () => {
          if (!deleting) return;
          setBusy(true);
          const done = await handleDeleteEpisode(deleting.uuid);
          setBusy(false);
          if (done) setDeleting(null); // or the notice says why, and the question stays for another try
        }}
        loading={busy}
        title="Delete this episode for good?"
        message={`The facts that come only from “${deleting?.name}” of ${formatDate(deleting?.created_at)} are deleted with it. Facts that another episode says too are kept. You cannot take this back.`}
        confirmLabel="Delete episode and its facts"
      />
    </div>
  );
}
