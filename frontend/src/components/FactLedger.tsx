"use client";

import { Search, Info, Trash2, Database, CalendarX } from "lucide-react";

import type { MemoryFact } from "@/types";

interface FactLedgerProps {
  ledgerSearch: string;
  setLedgerSearch: (v: string) => void;
  filteredEdges: MemoryFact[];
  handleFetchLineage: (edgeUuid: string) => Promise<void>;
  handleDeleteEdge: (edgeUuid: string) => Promise<void>;
  handleInvalidateEdge: (edgeUuid: string) => Promise<void>;
}

export default function FactLedger({
  ledgerSearch,
  setLedgerSearch,
  filteredEdges,
  handleFetchLineage,
  handleDeleteEdge,
  handleInvalidateEdge,
}: FactLedgerProps) {
  return (
    <div className="bg-panel border border-line rounded-xl overflow-hidden">
      <div className="px-5 py-4 border-b border-line flex flex-col sm:flex-row justify-between items-start sm:items-center gap-3">
        <div>
          <h2 className="text-sm font-semibold text-ink">Fact ledger</h2>
          <p className="text-xs text-muted mt-0.5">
            Extracted entity relationships with lineage and temporal invalidation
          </p>
        </div>

        <div className="relative w-full sm:w-72">
          <Search
            aria-hidden="true"
            className="absolute left-2.5 top-1/2 -translate-y-1/2 h-3.5 w-3.5 text-muted pointer-events-none"
          />
          <input
            type="search"
            aria-label="Filter facts"
            value={ledgerSearch}
            onChange={(e) => setLedgerSearch(e.target.value)}
            placeholder="Filter facts…"
            className="w-full h-8 bg-panel-2 border border-line rounded-lg pl-8 pr-3 text-xs text-ink focus:border-line-strong transition-colors"
          />
        </div>
      </div>

      {filteredEdges.length > 0 ? (
        <div className="overflow-x-auto">
          <table className="w-full text-left border-collapse">
            <thead>
              <tr className="border-b border-line text-xs font-medium text-muted bg-panel-2/40">
                <th className="py-2.5 pl-5 pr-4 font-medium">Subject</th>
                <th className="py-2.5 pr-4 font-medium">Relation</th>
                <th className="py-2.5 pr-4 font-medium">Object</th>
                <th className="py-2.5 pr-4 font-medium">Fact</th>
                <th className="py-2.5 pr-5 text-right font-medium">Actions</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-line text-xs text-ink-2">
              {filteredEdges.map((edge) => (
                <tr
                  key={edge.uuid}
                  className="hover:bg-panel-2/70 transition-colors"
                >
                  <td className="py-3 pl-5 pr-4 font-medium text-ink whitespace-nowrap">
                    {edge.source_node_name}
                  </td>
                  <td className="py-3 pr-4 whitespace-nowrap">
                    <span className="px-2 py-0.5 bg-panel-3 border border-line-strong text-ink-2 font-mono text-[11px] rounded-md">
                      {edge.name}
                    </span>
                  </td>
                  <td className="py-3 pr-4 font-medium text-ink whitespace-nowrap">
                    {edge.target_node_name}
                  </td>
                  <td
                    className="py-3 pr-4 text-muted max-w-md truncate"
                    title={edge.fact}
                  >
                    {edge.fact}
                  </td>
                  <td className="py-3 pr-5 text-right whitespace-nowrap">
                    <div className="inline-flex items-center gap-0.5">
                      <button
                        type="button"
                        onClick={() => handleFetchLineage(edge.uuid)}
                        className="p-1.5 text-muted hover:text-ink hover:bg-panel-3 rounded-md transition-colors cursor-pointer"
                        title="View source lineage"
                        aria-label={`View source lineage for ${edge.source_node_name} ${edge.name} ${edge.target_node_name}`}
                      >
                        <Info className="w-3.5 h-3.5" />
                      </button>
                      <button
                        type="button"
                        onClick={() => handleInvalidateEdge(edge.uuid)}
                        className="p-1.5 text-muted hover:text-amber-400 hover:bg-amber-500/10 rounded-md transition-colors cursor-pointer"
                        title="Mark fact no longer true (temporal invalidation)"
                        aria-label={`Invalidate fact ${edge.source_node_name} ${edge.name} ${edge.target_node_name}`}
                      >
                        <CalendarX className="w-3.5 h-3.5" />
                      </button>
                      <button
                        type="button"
                        onClick={() => handleDeleteEdge(edge.uuid)}
                        className="p-1.5 text-muted hover:text-red-400 hover:bg-red-500/10 rounded-md transition-colors cursor-pointer"
                        title="Delete relationship"
                        aria-label={`Delete fact ${edge.source_node_name} ${edge.name} ${edge.target_node_name}`}
                      >
                        <Trash2 className="w-3.5 h-3.5" />
                      </button>
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <div className="py-14 flex flex-col items-center justify-center text-center">
          <Database className="w-6 h-6 text-faint mb-2" aria-hidden="true" />
          <p className="text-xs text-muted">No matching facts.</p>
        </div>
      )}
    </div>
  );
}
