"use client";

import React, { useEffect, useRef } from "react";
import { Check, Copy, RefreshCw, Search, X } from "lucide-react";

import { NoLongerTrue } from "@/components/FactLedger";
import { useCopied } from "@/hooks/useCopied";
import { useLayer } from "@/hooks/useLayer";
import type { ContextBudget } from "@/hooks/useSearch";
import { endedAt, type FactEnd } from "@/lib/factDates";

interface FoundFact extends FactEnd {
  fact: string;
  uuid?: string;
  name?: string;
  source_node_name?: string;
  target_node_name?: string;
  /** Names of the two entities as the server sends them; the ones above are looked up in the
   *  entities the page has loaded and are a uuid for one it has not. */
  source?: string;
  target?: string;
}

interface HybridResults {
  edges: FoundFact[];
  nodes: Array<{ name: string; summary: string | null }>;
  episodes: Array<{ name: string; content: string }>;
  communities: Array<{ name: string; summary: string | null }>;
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
  /** The facts of `searchResults` as the server sent them, with their dates and uuid. */
  foundFacts?: FoundFact[];
  /** What went wrong with the last search, in words for a person. */
  searchError?: string | null;
  /** Found by the words alone, because the server could not look for the meaning. */
  wordsOnly: boolean;
  hybridResults: HybridResults | null;
  contextBlock: string;
  contextBudget: ContextBudget | null;
  handleFetchLineage: (edgeUuid: string) => Promise<void>;
}

const MODES = [
  ["edges", "Facts", "The saved facts that fit best."],
  ["hybrid", "Everything", "The facts, entities, episodes and communities that fit best."],
  ["context", "For the agent", "The text an agent is handed when it asks memory this question."],
] as const;

const CARD = "bg-panel-2 border border-line rounded-lg p-3 space-y-1.5";

function Section({ title, children }: { title: string; children: React.ReactNode[] }) {
  if (children.length === 0) return null;
  return (
    <section className="space-y-2">
      <h3 className="text-xs text-muted">
        {title} ({children.length})
      </h3>
      {children}
    </section>
  );
}

/** "6 of 41 facts, 0 of 10 episodes": what the limit cut, by kind. */
function cutBy(budget: ContextBudget): string {
  return Object.entries(budget.offered)
    .filter(([kind, n]) => n > (budget.kept[kind] ?? 0))
    .map(([kind, n]) => `${budget.kept[kind] ?? 0} of ${n} ${kind === "code" ? "pieces of code" : kind}`)
    .join(", ");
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
  foundFacts,
  searchError,
  wordsOnly,
  hybridResults,
  contextBlock,
  contextBudget,
  handleFetchLineage,
}: SearchOverlayProps) {
  const form = useRef<HTMLFormElement>(null);
  const [copied, copy] = useCopied(contextBlock);

  // Another kind of result needs another search, if there is a question. The form is not there while
  // the panel is closed.
  useEffect(() => {
    if (form.current?.checkValidity()) form.current.requestSubmit();
  }, [searchType]);

  const close = () => {
    setShowSearchResults(false);
    setGlobalSearchQuery("");
  };
  const box = useLayer(showSearchResults, close, false);

  if (!showSearchResults) return null;

  const dated = Boolean(startDate || endDate);
  const unanswered =
    (searchType === "hybrid" && !hybridResults) || (searchType === "context" && !contextBudget);
  const facts: FoundFact[] =
    searchType === "hybrid"
      ? (hybridResults?.edges ?? [])
      : (foundFacts ?? searchResults.map((fact) => ({ fact })));
  const others = searchType === "hybrid" && hybridResults;
  const found =
    facts.length +
    (others ? others.nodes.length + others.episodes.length + others.communities.length : 0);

  return (
    <aside
      ref={box}
      aria-label="Search memory"
      className="fixed inset-y-0 right-0 w-full max-w-[440px] bg-panel border-l border-line shadow-2xl z-40 flex flex-col animate-slide-left motion-reduce:animate-none"
    >
      <form ref={form} onSubmit={handleGlobalSearch} className="px-5 py-3.5 border-b border-line space-y-2.5 shrink-0">
        <div className="flex items-center gap-2">
          <div className="relative flex-1">
            <Search
              aria-hidden="true"
              className="absolute left-2.5 top-1/2 -translate-y-1/2 h-3.5 w-3.5 text-muted pointer-events-none"
            />
            <input
              type="search"
              aria-label="Question"
              required
              value={globalSearchQuery}
              onChange={(e) => setGlobalSearchQuery(e.target.value)}
              placeholder="Ask memory…"
              className="w-full h-9 bg-panel-2 border border-line rounded-lg pl-8 pr-3 text-sm text-ink focus:border-line-strong transition-colors"
            />
          </div>
          <button
            type="button"
            onClick={close}
            aria-label="Close search"
            className="p-1.5 -mr-1.5 hover:bg-panel-3 rounded-md text-muted hover:text-ink transition-colors cursor-pointer"
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        <div className="flex bg-panel-2 rounded-lg p-0.5 border border-line gap-0.5 text-xs">
          {MODES.map(([key, label]) => (
            <button
              key={key}
              type="button"
              aria-pressed={searchType === key}
              onClick={() => setSearchType(key)}
              className={`flex-1 py-1.5 rounded-md font-medium text-center transition-colors cursor-pointer ${
                searchType === key ? "bg-ink text-canvas" : "text-muted hover:text-ink hover:bg-panel-3"
              }`}
            >
              {label}
            </button>
          ))}
        </div>
        <p className="text-xs text-muted">{MODES.find(([key]) => key === searchType)![2]}</p>

        <details className="text-xs">
          <summary className="w-fit text-ink-2 hover:text-ink cursor-pointer">
            {dated ? "Limited to a time" : "Limit to a time"}
          </summary>
          <div className="mt-2 flex items-end gap-2">
            <label className="flex-1 min-w-0 text-muted">
              From
              <input
                type="date"
                value={startDate}
                max={endDate || undefined}
                onChange={(e) => setStartDate(e.target.value)}
                className="mt-1 w-full h-8 bg-panel-2 border border-line rounded-md px-2 text-xs focus:border-line-strong"
              />
            </label>
            <label className="flex-1 min-w-0 text-muted">
              Before
              <input
                type="date"
                value={endDate}
                min={startDate || undefined}
                onChange={(e) => setEndDate(e.target.value)}
                className="mt-1 w-full h-8 bg-panel-2 border border-line rounded-md px-2 text-xs focus:border-line-strong"
              />
            </label>
            <button type="submit" className="btn-second h-8 px-3 text-xs cursor-pointer">
              Search
            </button>
          </div>
          <p className="mt-1.5 text-muted">
            Counts the day a fact became true or an episode was sent. Entities have no such day and are
            left out.
          </p>
        </details>
      </form>

      <div className="flex-1 p-5 overflow-y-auto space-y-5 text-sm">
        {wordsOnly && !searching && !searchError && !unanswered && (
          <p className="rounded-lg border border-amber-500/25 bg-amber-500/10 text-amber-300 px-3 py-2 text-xs leading-relaxed">
            Searched by words only, because the embedding model of the server does not answer. What says the same in
            other words may be missing.
          </p>
        )}
        {searching ? (
          <p role="status" className="flex items-center justify-center py-12 gap-2 text-muted">
            <RefreshCw aria-hidden="true" className="w-3.5 h-3.5 animate-spin motion-reduce:animate-none" />
            Searching…
          </p>
        ) : searchError || unanswered ? (
          <p role="status" className="py-12 text-center text-muted leading-relaxed">
            {searchError ?? "Write a question above and press Enter."}
          </p>
        ) : searchType === "context" && contextBudget ? (
          <>
            {contextBudget.budget_too_small ? (
              <p className="rounded-lg border border-amber-500/25 bg-amber-500/10 text-amber-300 px-3 py-2 text-xs leading-relaxed">
                An agent gets nothing here: {cutBy(contextBudget)} fit into the limit of{" "}
                {contextBudget.max_tokens?.toLocaleString("en")} tokens. Raise CONTEXT_MAX_TOKENS on the server.
              </p>
            ) : contextBudget.truncated ? (
              <p className="rounded-lg border border-amber-500/25 bg-amber-500/10 text-amber-300 px-3 py-2 text-xs leading-relaxed">
                Shortened to {contextBudget.max_tokens?.toLocaleString("en")} tokens: {cutBy(contextBudget)} are
                in this text. An agent can ask for more with max_tokens, and CONTEXT_MAX_TOKENS on the
                server raises it for all.
              </p>
            ) : (
              !contextBlock && (
                <p role="status" className="py-12 text-center text-muted leading-relaxed">
                  Nothing was found in this memory, so an agent gets an empty answer.
                </p>
              )
            )}
            {contextBlock && (
              <div className="space-y-2">
                {/* Browsers offer no clipboard to a page served over plain http. */}
                {navigator.clipboard && (
                  <button
                    type="button"
                    onClick={copy}
                    className="ml-auto flex items-center gap-1.5 text-xs text-ink-2 hover:text-ink transition-colors cursor-pointer"
                  >
                    {copied === "yes" ? (
                      <Check aria-hidden="true" className="w-3 h-3" />
                    ) : (
                      <Copy aria-hidden="true" className="w-3 h-3" />
                    )}
                    {copied === "yes" ? "Copied" : "Copy text"}
                  </button>
                )}
                {copied === "failed" && (
                  <p role="alert" className="text-xs text-muted">
                    Could not copy. Select the text below and copy it yourself.
                  </p>
                )}
                <pre className="bg-canvas border border-line text-ink rounded-lg p-3.5 text-xs leading-relaxed whitespace-pre-wrap break-words font-mono">
                  {contextBlock}
                </pre>
              </div>
            )}
          </>
        ) : found === 0 ? (
          <p role="status" className="py-12 text-center text-muted leading-relaxed">
            Nothing in this memory fits. Try other words{dated ? " or a longer time" : ""}.
          </p>
        ) : (
          <>
            <Section title="Facts">
              {facts.map((f, i) => (
                <div key={f.uuid ?? i} className={CARD}>
                  <p className={`leading-relaxed break-words ${endedAt(f) ? "text-muted" : "text-ink"}`}>
                    {f.fact}
                  </p>
                  <NoLongerTrue fact={f} />
                  {f.name && (
                    <p className="text-xs text-muted break-words">
                      {[f.source ?? f.source_node_name, f.name, f.target ?? f.target_node_name]
                        .filter(Boolean)
                        .join(" · ")}
                    </p>
                  )}
                  {f.uuid && (
                    <button
                      type="button"
                      onClick={() => handleFetchLineage(f.uuid!)}
                      className="text-xs text-ink-2 hover:text-ink underline underline-offset-2 decoration-line-strong cursor-pointer"
                    >
                      Where this comes from
                    </button>
                  )}
                </div>
              ))}
            </Section>
            {others && (
              <>
                <Section title="Entities">
                  {others.nodes.map((n, i) => (
                    <div key={i} className={CARD}>
                      <p className="font-medium text-ink">{n.name}</p>
                      {n.summary && <p className="text-ink-2 leading-relaxed">{n.summary}</p>}
                    </div>
                  ))}
                </Section>
                <Section title="Episodes">
                  {others.episodes.map((ep, i) => (
                    <div key={i} className={CARD}>
                      <p className="text-xs text-muted">{ep.name}</p>
                      <p className="text-ink-2 line-clamp-4 leading-relaxed whitespace-pre-line break-words">
                        {ep.content}
                      </p>
                    </div>
                  ))}
                </Section>
                <Section title="Communities">
                  {others.communities.map((c, i) => (
                    <div key={i} className={CARD}>
                      <p className="font-medium text-ink">{c.name}</p>
                      {c.summary && <p className="text-ink-2 leading-relaxed">{c.summary}</p>}
                    </div>
                  ))}
                </Section>
              </>
            )}
          </>
        )}
      </div>
    </aside>
  );
}
