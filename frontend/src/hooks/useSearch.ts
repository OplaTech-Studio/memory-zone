"use client";

import { useState, useCallback } from "react";
import { API_BASE, NO_CONNECTION } from "@/lib/api";
import type { MemoryEntity, MemoryFact } from "@/types";

export interface ContextBudget {
  max_tokens: number | null;
  truncated: boolean;
  budget_too_small?: boolean;
  dropped: Record<string, number>;
  kept: Record<string, number>;
  offered: Record<string, number>;
}

export function useSearch(
  projectId: string,
  // Either credential works: verify_caller accepts this session's JWT or an API key.
  authToken: string | null,
  entities: MemoryEntity[],
) {
  const [globalSearchQuery, setGlobalSearchQuery] = useState("");
  const [searchResults, setSearchResults] = useState<string[]>([]);
  const [foundFacts, setFoundFacts] = useState<MemoryFact[]>([]);
  const [searchError, setSearchError] = useState<string | null>(null);
  const [showSearchResults, setShowSearchResults] = useState(false);
  const [searching, setSearching] = useState(false);
  const [searchType, setSearchType] = useState<"edges" | "hybrid" | "context">("edges");
  const [contextBlock, setContextBlock] = useState("");
  // The API caps the assembled block (CONTEXT_MAX_TOKENS / max_tokens) and reports what it held
  // back. Keeping it is not optional decoration: without it a shortened block looks exactly like
  // a complete one, which is the same silent-truncation failure that had to be fixed in the MCP
  // tool. `offered` vs `kept` is what separates "memory knows little" from "the cap hid it".
  const [contextBudget, setContextBudget] = useState<ContextBudget | null>(null);
  const [startDate, setStartDate] = useState("");
  const [endDate, setEndDate] = useState("");
  const [hybridResults, setHybridResults] = useState<{
    edges: any[];
    nodes: any[];
    episodes: any[];
    communities: any[];
  } | null>(null);

  const handleGlobalSearch = useCallback(async (e: React.FormEvent) => {
    e.preventDefault();
    if (!globalSearchQuery.trim()) return;

    setSearching(true);
    setShowSearchResults(true);
    setSearchResults([]);
    setFoundFacts([]);
    setSearchError(null);
    setHybridResults(null);
    setContextBlock("");
    setContextBudget(null);
    try {
      const endpoint = searchType === "context" ? "/memory/context" : "/memory/search";
      const res = await fetch(`${API_BASE}${endpoint}`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Authorization: `Bearer ${authToken}`,
        },
        body: JSON.stringify({
          project_id: projectId,
          // No agent_id: the backend then resolves EVERY subgroup under the project, which is
          // what the graph/ledger/episodes views already show. Pinning one agent here made the
          // search box find nothing for memories any other agent had ingested.
          agent_id: null,
          query: globalSearchQuery,
          num_results: 10,
          search_type: searchType,
          start_date: startDate || null,
          end_date: endDate || null,
        }),
      });

      if (res.ok) {
        const data = await res.json();
        if (searchType === "context") {
          setContextBlock(data.context || "");
          setContextBudget(data.budget || null);
        } else if (searchType === "hybrid") {
          const entityMap = new Map(entities.map((e: any) => [e.uuid, e.name]));
          const mappedHybridEdges = (data.edges || []).map((edge: any) => ({
            ...edge,
            source_node_name: entityMap.get(edge.source_node_uuid) || edge.source_node_uuid,
            target_node_name: entityMap.get(edge.target_node_uuid) || edge.target_node_uuid,
          }));
          setHybridResults({
            edges: mappedHybridEdges,
            nodes: data.nodes || [],
            episodes: data.episodes || [],
            communities: data.communities || [],
          });
        } else {
          setSearchResults(data.context || []);
          setFoundFacts(data.raw_edges || []);
        }
      } else {
        setSearchError("Could not search the memory of this project. Try again in a moment.");
      }
    } catch {
      setSearchError(NO_CONNECTION);
    } finally {
      setSearching(false);
    }
  }, [globalSearchQuery, projectId, authToken, searchType, startDate, endDate, entities]);

  return {
    globalSearchQuery,
    setGlobalSearchQuery,
    searchResults,
    foundFacts,
    searchError,
    showSearchResults,
    setShowSearchResults,
    searching,
    searchType,
    setSearchType,
    startDate,
    setStartDate,
    endDate,
    setEndDate,
    hybridResults,
    contextBlock,
    contextBudget,
    handleGlobalSearch,
  };
}
