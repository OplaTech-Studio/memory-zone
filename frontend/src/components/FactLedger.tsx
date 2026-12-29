"use client";

import { useState } from "react";
import { CalendarX, FileText, Search, Trash2 } from "lucide-react";

import ConfirmDialog from "@/components/ConfirmDialog";
import { clip } from "@/lib/clip";
import { endedAt, type FactEnd } from "@/lib/factDates";
import { formatDate } from "@/lib/formatDate";
import type { MemoryFact } from "@/types";

interface FactLedgerProps {
  ledgerSearch: string;
  setLedgerSearch: (v: string) => void;
  filteredEdges: (MemoryFact & FactEnd)[];
  handleFetchLineage: (edgeUuid: string) => Promise<void>;
  /** Both return whether it was done. */
  handleDeleteEdge: (edgeUuid: string) => Promise<boolean>;
  handleInvalidateEdge: (edgeUuid: string) => Promise<boolean>;
  /** Facts the project has beyond the ones that were loaded. */
  notListed?: number;
  loading?: boolean;
  failed?: boolean;
}

/** What a view of the memory says while it has nothing to show. */
export function NothingToShow({
  what,
  loading,
  failed,
}: {
  what: string;
  loading?: boolean;
  failed?: boolean;
}) {
  const link = "text-ink underline underline-offset-2 decoration-line-strong hover:decoration-ink";
  return (
    <div role="status" className="px-5 py-14 text-center text-sm text-muted leading-relaxed">
      {loading ? (
        <p>Loading {what}…</p>
      ) : failed ? (
        <p>Could not load the {what}. Click Refresh at the top to try again.</p>
      ) : (
        <>
          <p className="font-medium text-ink">No {what} yet</p>
          <p className="mt-1">
            <a href="?tab=keys" className={link}>Connect an agent</a> or{" "}
            <a href="?tab=knowledge" className={link}>upload a document</a>, and {what} show up here.
          </p>
        </>
      )}
    </div>
  );
}

const ROWS = 200;

/** Marks a fact that has ended; nothing for one that holds. */
export function NoLongerTrue({ fact }: { fact: FactEnd }) {
  const ended = endedAt(fact);
  return ended && <p className="text-xs text-amber-400">No longer true since {formatDate(ended)}</p>;
}

export default function FactLedger({
  ledgerSearch,
  setLedgerSearch,
  filteredEdges,
  handleFetchLineage,
  handleDeleteEdge,
  handleInvalidateEdge,
  notListed = 0,
  loading,
  failed,
}: FactLedgerProps) {
  const [asking, setAsking] = useState<{ what: "end" | "delete"; fact: MemoryFact } | null>(null);
  const [busy, setBusy] = useState(false);
  const ending = asking?.what === "end";
  const asked = clip(asking?.fact.fact ?? "", 300); // what happens to it stands after it
  const count = filteredEdges.length;
  // A row is a dozen elements: thousands at once would make every key typed into the filter wait.
  const [shown, setShown] = useState(ROWS);

  const action =
    "inline-flex items-center gap-1.5 px-2 py-1.5 rounded-md text-xs text-muted transition-colors cursor-pointer";
  const filterBy = (text: string) => (
    <button
      type="button"
      onClick={() => setLedgerSearch(text)}
      title={`Show only facts with ${text}`}
      className="text-left text-ink-2 hover:text-ink hover:underline underline-offset-2 cursor-pointer"
    >
      {text}
    </button>
  );

  return (
    <div className="bg-panel border border-line rounded-xl overflow-hidden">
      {(count > 0 || ledgerSearch) && (
        <div className="px-5 py-3 border-b border-line flex flex-wrap items-center gap-x-4 gap-y-2">
          <div className="relative w-full sm:w-80">
            <Search
              aria-hidden="true"
              className="absolute left-2.5 top-1/2 -translate-y-1/2 h-3.5 w-3.5 text-muted pointer-events-none"
            />
            <input
              type="search"
              aria-label="Filter facts"
              value={ledgerSearch}
              onChange={(e) => {
                setLedgerSearch(e.target.value);
                setShown(ROWS);
              }}
              placeholder="Filter by word, entity or label…"
              className="w-full h-8 bg-panel-2 border border-line rounded-lg pl-8 pr-3 text-xs text-ink focus:border-line-strong transition-colors"
            />
          </div>
          <p role="status" className="text-xs text-muted">
            {count > 0 &&
              `${count.toLocaleString("en")} ${count === 1 ? "fact" : "facts"}${ledgerSearch ? " with this" : ""}, newest first. `}
            {notListed > 0 &&
              (loading
                ? `Loading ${notListed.toLocaleString("en")} more…`
                : `${notListed.toLocaleString("en")} more are not in this list. Search memory at the top to find them.`)}
          </p>
        </div>
      )}

      {count > 0 ? (
        <ul className="divide-y divide-line">
          {filteredEdges.slice(0, shown).map((fact) => {
            const ended = endedAt(fact) !== null;
            return (
              <li
                key={fact.uuid}
                className="px-5 py-3.5 flex flex-col lg:flex-row lg:items-start lg:justify-between gap-x-8 gap-y-2 hover:bg-panel-2/60 transition-colors"
              >
                <div className="min-w-0 max-w-3xl space-y-1.5">
                  <p className={`text-sm leading-relaxed break-words ${ended ? "text-muted" : "text-ink"}`}>
                    {fact.fact}
                  </p>
                  <NoLongerTrue fact={fact} />
                  <div className="flex flex-wrap items-baseline gap-x-4 gap-y-1 text-xs text-muted">
                    <span className="flex flex-wrap items-baseline gap-x-2">
                      {filterBy(fact.source_node_name)}
                      <span className="text-[0.6875rem]">{fact.name}</span>
                      {filterBy(fact.target_node_name)}
                    </span>
                    <span>saved {formatDate(fact.created_at)}</span>
                  </div>
                </div>

                <div className="flex flex-wrap gap-x-1 -ml-2 lg:ml-0 lg:-mt-0.5 shrink-0">
                  <button
                    type="button"
                    onClick={() => handleFetchLineage(fact.uuid)}
                    aria-label={`Source of: ${fact.fact}`}
                    title="Show where this fact comes from"
                    className={`${action} hover:text-ink hover:bg-panel-3`}
                  >
                    <FileText aria-hidden="true" className="w-3.5 h-3.5" />
                    Source
                  </button>
                  {!ended && (
                    <button
                      type="button"
                      onClick={() => setAsking({ what: "end", fact })}
                      aria-label={`Mark as no longer true: ${fact.fact}`}
                      title="For what was true and has changed. It stays in the history."
                      className={`${action} hover:text-amber-400 hover:bg-amber-500/10`}
                    >
                      <CalendarX aria-hidden="true" className="w-3.5 h-3.5" />
                      Mark as no longer true
                    </button>
                  )}
                  <button
                    type="button"
                    onClick={() => setAsking({ what: "delete", fact })}
                    aria-label={`Delete: ${fact.fact}`}
                    title="For what was never true. It is removed for good."
                    className={`${action} hover:text-red-400 hover:bg-red-500/10`}
                  >
                    <Trash2 aria-hidden="true" className="w-3.5 h-3.5" />
                    Delete
                  </button>
                </div>
              </li>
            );
          })}
          {count > shown && (
            <li className="px-5 py-3.5 text-center">
              <button
                type="button"
                onClick={() => setShown(shown + ROWS)}
                className="btn-second px-3.5 py-1.5 text-xs cursor-pointer"
              >
                Show {Math.min(ROWS, count - shown)} more
              </button>
            </li>
          )}
        </ul>
      ) : ledgerSearch ? (
        <div role="status" className="px-5 py-14 text-center text-sm text-muted leading-relaxed">
          <p className="font-medium text-ink">No fact here has “{ledgerSearch}” in it</p>
          <p className="mt-1">
            The search at the top also finds facts by their meaning.{" "}
            <button
              type="button"
              onClick={() => setLedgerSearch("")}
              className="text-ink underline underline-offset-2 decoration-line-strong hover:decoration-ink cursor-pointer"
            >
              Clear the filter
            </button>
          </p>
        </div>
      ) : (
        <NothingToShow what="facts" loading={loading} failed={failed} />
      )}

      <ConfirmDialog
        open={asking !== null}
        onClose={() => setAsking(null)}
        onConfirm={async () => {
          if (!asking) return;
          setBusy(true);
          const done = await (ending ? handleInvalidateEdge : handleDeleteEdge)(asking.fact.uuid);
          setBusy(false);
          if (done) setAsking(null); // or the notice says why, and the question stays for another try
        }}
        loading={busy}
        title={ending ? "Mark this fact as no longer true?" : "Delete this fact for good?"}
        message={
          ending
            ? `“${asked}” It stays in the history with today as its end, and agents that find it are told so. You cannot take this back.`
            : `“${asked}” It is gone from the history too, so delete only what was never true. For what was true once, choose “Mark as no longer true”. You cannot take this back.`
        }
        confirmLabel={ending ? "Mark as no longer true" : "Delete fact"}
        variant={ending ? "warning" : "danger"}
      />
    </div>
  );
}
