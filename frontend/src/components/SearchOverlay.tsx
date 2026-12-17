"use client";

import React from "react";
import { Search, X, RefreshCw, Info, Copy } from "lucide-react";
import type { ContextBudget } from "@/hooks/useSearch";

interface HybridResults {
  edges: Array<{
    uuid: string;
    source_node_name: string;
    name: string;
    target_node_name: string;
    fact: string;
  }>;
  nodes: Array<{ name: string; summary: string }>;
  episodes: Array<{ name: string; content: string }>;
  communities: Array<{ name: string; summary: string }>;
}

interface SearchOverlayProps {
  showSearchResults: boolean;
  setShowSearchResults: (v: boolean) => void;
  globalSearchQuery: string;
  setGlobalSearchQuery: (v: string) => void;
  searchType: "edges" | "hybrid" | "context";
  setSearchType: (v: "edges" | "hybrid" | "context") => void;
  startDate: string;
  setStartDate: (v: string) => void;
  endDate: string;
  setEndDate: (v: string) => void;
  handleGlobalSearch: (e: React.FormEvent) => Promise<void>;
  searching: boolean;
  searchResults: string[];
  hybridResults: HybridResults | null;
  contextBlock: string;
  contextBudget: ContextBudget | null;
  handleFetchLineage: (edgeUuid: string) => Promise<void>;
}

export default function SearchOverlay({
  showSearchResults,
  setShowSearchResults,
  globalSearchQuery,
  setGlobalSearchQuery,
  searchType,
  setSearchType,
  startDate,
  setStartDate,
  endDate,
  setEndDate,
  handleGlobalSearch,
  searching,
  searchResults,
  hybridResults,
  contextBlock,
  contextBudget,
  handleFetchLineage,
}: SearchOverlayProps) {
  if (!showSearchResults) return null;

  const close = () => {
    setShowSearchResults(false);
    setGlobalSearchQuery("");
  };

  return (
    <aside
      aria-label="Search results"
      className="fixed inset-y-0 right-0 w-full max-w-[440px] bg-panel border-l border-line shadow-2xl z-40 flex flex-col animate-slide-left motion-reduce:animate-none"
    >
      <div className="px-5 py-3.5 border-b border-line flex justify-between items-center shrink-0">
        <div className="flex items-center gap-2">
          <Search className="w-4 h-4 text-muted" aria-hidden="true" />
          <h2 className="text-sm font-semibold text-ink">Search results</h2>
        </div>
        <button
          type="button"
          onClick={close}
          aria-label="Close search results"
          className="p-1.5 hover:bg-panel-3 rounded-md text-muted hover:text-ink transition-colors cursor-pointer"
        >
          <X className="w-4 h-4" />
        </button>
      </div>

      <div className="flex-1 p-5 overflow-y-auto space-y-4">
        <div className="bg-panel-2 border border-line rounded-xl p-3.5 space-y-3">
          <div className="space-y-1.5">
            <span className="text-xs font-medium text-muted block">Mode</span>
            <div className="flex bg-panel rounded-lg p-0.5 border border-line gap-0.5 text-xs">
              {(
                [
                  ["edges", "Facts"],
                  ["hybrid", "Hybrid"],
                  ["context", "Context"],
                ] as const
              ).map(([key, label]) => (
                <button
                  key={key}
                  type="button"
                  onClick={() => setSearchType(key)}
                  className={`flex-1 py-1.5 rounded-md font-medium text-center transition-colors cursor-pointer ${
                    searchType === key
                      ? "bg-ink text-canvas"
                      : "text-muted hover:text-ink hover:bg-panel-2"
                  }`}
                >
                  {label}
                </button>
              ))}
            </div>
          </div>

          <div className="grid grid-cols-2 gap-2 text-xs">
            <div>
              <label htmlFor="search-start-date" className="text-[11px] font-medium text-muted block mb-1">
                Start date
              </label>
              <input
                id="search-start-date"
                type="date"
                value={startDate}
                onChange={(e) => setStartDate(e.target.value)}
                className="w-full bg-panel border border-line rounded-md px-2 py-1 text-xs focus:border-line-strong"
              />
            </div>
            <div>
              <label htmlFor="search-end-date" className="text-[11px] font-medium text-muted block mb-1">
                End date
              </label>
              <input
                id="search-end-date"
                type="date"
                value={endDate}
                onChange={(e) => setEndDate(e.target.value)}
                className="w-full bg-panel border border-line rounded-md px-2 py-1 text-xs focus:border-line-strong"
              />
            </div>
          </div>

          <button
            type="button"
            onClick={(e) => handleGlobalSearch(e)}
            className="btn-second w-full py-1.5 text-xs flex items-center justify-center gap-1.5 cursor-pointer"
          >
            <RefreshCw className="w-3.5 h-3.5" />
            Apply filters
          </button>
        </div>

        <div className="text-xs bg-panel-2/60 border border-line rounded-lg px-3.5 py-2.5 text-ink-2">
          <span className="text-muted mr-1.5">Query:</span>
          <span className="font-mono">{globalSearchQuery}</span>
        </div>

        {searching ? (
          <div className="flex items-center justify-center py-12 gap-2 text-xs text-muted">
            <RefreshCw className="w-3.5 h-3.5 animate-spin motion-reduce:animate-none text-ink" />
            Searching temporal graph…
          </div>
        ) : searchType === "context" ? (
          <>
            <div className="flex items-center justify-between">
              <h3 className="text-xs font-medium text-muted">Compiled context block</h3>
              {contextBlock && (
                <button
                  type="button"
                  onClick={() => navigator.clipboard?.writeText(contextBlock)}
                  className="inline-flex items-center gap-1 text-xs text-ink-2 hover:text-ink transition-colors cursor-pointer"
                >
                  <Copy className="w-3 h-3" />
                  Copy
                </button>
              )}
            </div>
            {contextBudget?.truncated && (
              <div className="text-xs rounded-lg border border-amber-500/25 bg-amber-500/10 text-amber-300 px-3 py-2 leading-relaxed">
                Shortened to fit max_tokens={contextBudget.max_tokens ?? "—"}:{" "}
                {Object.entries(contextBudget.dropped)
                  .filter(([, n]) => n > 0)
                  .map(([k, n]) => `${n} ${k}`)
                  .join(", ")}{" "}
                withheld of{" "}
                {Object.values(contextBudget.offered).reduce((a, b) => a + b, 0)} matching items.
                Raise CONTEXT_MAX_TOKENS to see the rest.
              </div>
            )}
            {contextBlock ? (
              <pre className="bg-canvas border border-line text-ink rounded-lg p-3.5 text-xs leading-relaxed whitespace-pre-wrap break-words font-mono overflow-x-auto">
                {contextBlock}
              </pre>
            ) : (
              <div className="text-center py-12 text-xs text-muted leading-relaxed">
                {contextBudget?.budget_too_small
                  ? `The token cap left no room for any item, so nothing was returned — memory does hold ${Object.values(
                      contextBudget.offered,
                    ).reduce((a, b) => a + b, 0)} matching item(s). Raise CONTEXT_MAX_TOKENS.`
                  : "No context found for this query."}
              </div>
            )}
          </>
        ) : searchType === "edges" ? (
          <>
            <h3 className="text-xs font-medium text-muted">Extracted facts</h3>
            {searchResults.length > 0 ? (
              <ul className="space-y-2">
                {searchResults.map((res, i) => (
                  <li
                    key={i}
                    className="bg-panel-2 border border-line rounded-lg p-3 text-xs text-ink-2 leading-relaxed"
                  >
                    {res}
                  </li>
                ))}
              </ul>
            ) : (
              <div className="text-center py-12 text-xs text-muted">
                No matching facts found.
              </div>
            )}
          </>
        ) : (
          <div className="space-y-4">
            <section className="space-y-2">
              <h3 className="text-xs font-medium text-muted">Facts</h3>
              {hybridResults?.edges && hybridResults.edges.length > 0 ? (
                <div className="space-y-2">
                  {hybridResults.edges.map((e, idx) => (
                    <div
                      key={idx}
                      className="bg-panel-2 border border-line rounded-lg p-3 text-xs space-y-1"
                    >
                      <div className="font-medium text-ink">
                        {e.source_node_name}{" "}
                        <span className="font-mono text-muted">{e.name}</span>{" "}
                        {e.target_node_name}
                      </div>
                      <p className="text-ink-2 leading-relaxed">{e.fact}</p>
                      <button
                        type="button"
                        onClick={() => handleFetchLineage(e.uuid)}
                        className="pt-1 text-[11px] text-muted hover:text-ink transition-colors inline-flex items-center gap-1 cursor-pointer"
                      >
                        <Info className="w-3 h-3" /> Source lineage
                      </button>
                    </div>
                  ))}
                </div>
              ) : (
                <p className="text-xs text-muted">No facts matched.</p>
              )}
            </section>

            <section className="space-y-2">
              <h3 className="text-xs font-medium text-muted">Entities</h3>
              {hybridResults?.nodes && hybridResults.nodes.length > 0 ? (
                <div className="space-y-2">
                  {hybridResults.nodes.map((n, idx) => (
                    <div
                      key={idx}
                      className="bg-panel-2 border border-line rounded-lg p-3 text-xs space-y-1"
                    >
                      <div className="font-medium text-ink">{n.name}</div>
                      <p className="text-muted leading-relaxed">{n.summary}</p>
                    </div>
                  ))}
                </div>
              ) : (
                <p className="text-xs text-muted">No entities matched.</p>
              )}
            </section>

            <section className="space-y-2">
              <h3 className="text-xs font-medium text-muted">Communities</h3>
              {hybridResults?.communities && hybridResults.communities.length > 0 ? (
                <div className="space-y-2">
                  {hybridResults.communities.map((c, idx) => (
                    <div
                      key={idx}
                      className="bg-panel-2 border border-line rounded-lg p-3 text-xs space-y-1"
                    >
                      <div className="font-medium text-ink">{c.name}</div>
                      <p className="text-muted leading-relaxed">{c.summary}</p>
                    </div>
                  ))}
                </div>
              ) : (
                <p className="text-xs text-muted">No community clusters matched.</p>
              )}
            </section>

            <section className="space-y-2">
              <h3 className="text-xs font-medium text-muted">Episodes</h3>
              {hybridResults?.episodes && hybridResults.episodes.length > 0 ? (
                <div className="space-y-2">
                  {hybridResults.episodes.map((ep, idx) => (
                    <div
                      key={idx}
                      className="bg-panel-2 border border-line rounded-lg p-3 text-xs space-y-1"
                    >
                      <div className="font-medium text-ink">{ep.name}</div>
                      <p className="text-ink-2 line-clamp-3 leading-relaxed">{ep.content}</p>
                    </div>
                  ))}
                </div>
              ) : (
                <p className="text-xs text-muted">No source episodes matched.</p>
              )}
            </section>
          </div>
        )}
      </div>
    </aside>
  );
}
