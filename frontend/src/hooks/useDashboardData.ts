"use client";

import { useState, useCallback, useMemo } from "react";
import { API_BASE } from "@/lib/api";
import type { MemoryEntity, MemoryFact, Episode, Stats, RetrievalCostMetrics } from "@/types";

const EMPTY_STATS: Stats = {
  entity_count: 0,
  relationship_count: 0,
  episode_count: 0,
  total_tokens_used: 0,
  input_tokens: 0,
  output_tokens: 0,
  retrieval_calls: 0,
  retrieval_tokens: 0,
  // null, not 0: "never read" and "reads cost nothing" are different claims, and the card
  // renders "—" for the first rather than a figure nobody measured.
  retrieval_tokens_per_call: null,
};

export function useDashboardData(
  authToken: string | null,
  projectId: string,
  showNotice: (msg: string) => void,
) {
  const [entities, setEntities] = useState<MemoryEntity[]>([]);
  const [edges, setEdges] = useState<MemoryFact[]>([]);
  const [episodes, setEpisodes] = useState<Episode[]>([]);
  const [stats, setStats] = useState<Stats>(EMPTY_STATS);
  const [loading, setLoading] = useState(false);

  const [sagasList, setSagasList] = useState<any[]>([]);
  const [communitiesList, setCommunitiesList] = useState<any[]>([]);
  const [runningSagas, setRunningSagas] = useState(false);
  const [buildingCommunities, setBuildingCommunities] = useState(false);

  const [lineageData, setLineageData] = useState<{
    edge: any;
    episodes: any[];
  } | null>(null);

  const [ledgerSearch, setLedgerSearch] = useState("");

  // No "Context saved" figure is computed here any more, and none should be reintroduced.
  // What that card showed was a browser-side model, not a measurement: it assumed a
  // memory-less agent resends its whole episode history every turn, costed with characters/4,
  // against a hardcoded 900 tokens per retrieval — measured at ~4,400 when someone finally
  // checked — and it deliberately excluded the graph build cost because including it produced
  // 0%. The tokens it claimed to save are spent in the calling agent's process, on its own key,
  // which this dashboard cannot observe at any accuracy.
  //
  // What is reported instead is measured by the server: how often this project's memory is
  // read, and how large those reads actually are.
  const retrievalCost: RetrievalCostMetrics = useMemo(
    () => ({
      calls: stats.retrieval_calls ?? 0,
      perCall: stats.retrieval_tokens_per_call ?? null,
      total: stats.retrieval_tokens ?? 0,
    }),
    [stats.retrieval_calls, stats.retrieval_tokens_per_call, stats.retrieval_tokens],
  );

  const fetchSagasAndCommunities = useCallback(async () => {
    const headers = { Authorization: `Bearer ${authToken}` };
    try {
      const sagasRes = await fetch(`${API_BASE}/projects/${projectId}/sagas`, { headers });
      if (sagasRes.ok) {
        const data = await sagasRes.json();
        setSagasList(data.sagas || []);
      }
      const commRes = await fetch(`${API_BASE}/projects/${projectId}/communities`, { headers });
      if (commRes.ok) {
        const data = await commRes.json();
        setCommunitiesList(data.communities || []);
      }
    } catch (err) {
      console.error("Error loading sagas/communities:", err);
    }
  }, [projectId, authToken]);

  const fetchData = useCallback(async () => {
    if (!authToken || !projectId) return;

    setLoading(true);
    const headers = { Authorization: `Bearer ${authToken}` };

    try {
      const statsRes = await fetch(`${API_BASE}/projects/${projectId}/stats`, { headers });
      if (statsRes.ok) {
        const data = await statsRes.json();
        setStats(data.stats);
      } else {
        setStats(EMPTY_STATS);
        showNotice("Could not load stats for this project.");
      }

      const memRes = await fetch(`${API_BASE}/projects/${projectId}/memories`, { headers });
      if (memRes.ok) {
        const data = await memRes.json();
        const entitiesList = data.entities || [];
        const entityMap = new Map(entitiesList.map((e: any) => [e.uuid, e.name]));
        const mappedEdges = (data.edges || []).map((edge: any) => ({
          ...edge,
          source_node_name: entityMap.get(edge.source_node_uuid) || edge.source_node_uuid,
          target_node_name: entityMap.get(edge.target_node_uuid) || edge.target_node_uuid,
        }));
        setEntities(entitiesList);
        setEdges(mappedEdges);
      }

      const epRes = await fetch(`${API_BASE}/projects/${projectId}/episodes`, { headers });
      if (epRes.ok) {
        const data = await epRes.json();
        setEpisodes(data.episodes || []);
      }

      await fetchSagasAndCommunities();
    } catch (err) {
      console.error("Error fetching context lake data. Checking auth...", err);
      showNotice("Could not reach the server.");
    } finally {
      setLoading(false);
    }
  }, [projectId, authToken, fetchSagasAndCommunities, showNotice]);

  const handleRunSagas = useCallback(async () => {
    setRunningSagas(true);
    try {
      const res = await fetch(`${API_BASE}/projects/${projectId}/sagas/run`, {
        method: "POST",
        headers: { Authorization: `Bearer ${authToken}` },
      });
      if (res.ok) {
        const data = await res.json();
        showNotice(data.message || "Sagas run completed successfully!");
        fetchData();
      } else {
        showNotice("Failed to run sagas.");
      }
    } catch {
      showNotice("Network error running Sagas.");
    } finally {
      setRunningSagas(false);
    }
  }, [projectId, authToken, fetchData, showNotice]);

  const handleBuildCommunities = useCallback(async () => {
    setBuildingCommunities(true);
    try {
      const res = await fetch(`${API_BASE}/projects/${projectId}/communities/build`, {
        method: "POST",
        headers: { Authorization: `Bearer ${authToken}` },
      });
      if (res.ok) {
        const data = await res.json();
        showNotice(data.message || "Communities built successfully!");
        fetchData();
      } else {
        showNotice("Failed to build communities.");
      }
    } catch {
      showNotice("Network error building communities.");
    } finally {
      setBuildingCommunities(false);
    }
  }, [projectId, authToken, fetchData, showNotice]);

  const handleFetchLineage = useCallback(async (edgeUuid: string) => {
    try {
      const res = await fetch(`${API_BASE}/edges/${edgeUuid}/lineage`, {
        headers: { Authorization: `Bearer ${authToken}` },
      });
      if (res.ok) {
        const data = await res.json();
        setLineageData({ edge: data.edge, episodes: data.episodes });
      } else {
        showNotice("Failed to retrieve lineage information.");
      }
    } catch {
      showNotice("Network error retrieving lineage.");
    }
  }, [authToken, showNotice]);

  const handleDeleteEdge = useCallback(async (uuid: string) => {
    try {
      const res = await fetch(`${API_BASE}/edges/${uuid}`, {
        method: "DELETE",
        headers: { Authorization: `Bearer ${authToken}` },
      });
      if (res.ok) {
        showNotice("Fact relationship deleted successfully.");
        fetchData();
      } else {
        showNotice("Failed to delete this fact.");
      }
    } catch {
      showNotice("Network error deleting fact.");
    }
  }, [authToken, fetchData, showNotice]);

  const handleInvalidateEdge = useCallback(async (uuid: string) => {
    if (!confirm("Mark this fact as no longer true? It stays in the graph for history but drops from current-state search.")) return;
    try {
      const res = await fetch(`${API_BASE}/edges/${uuid}/invalidate`, {
        method: "POST",
        headers: { Authorization: `Bearer ${authToken}` },
      });
      if (res.ok) {
        showNotice("Fact invalidated (marked no longer true).");
        fetchData();
      } else {
        showNotice("Failed to invalidate this fact.");
      }
    } catch {
      showNotice("Network error invalidating fact.");
    }
  }, [authToken, fetchData, showNotice]);

  const handleDeleteEpisode = useCallback(async (uuid: string) => {
    if (!confirm("Deleting this episode will clean up associated facts that only belong to this interaction. Proceed?")) return;
    try {
      const res = await fetch(`${API_BASE}/episodes/${uuid}`, {
        method: "DELETE",
        headers: { Authorization: `Bearer ${authToken}` },
      });
      if (res.ok) {
        showNotice("Episode deleted. Graphiti is garbage collecting facts.");
        setTimeout(() => fetchData(), 2000);
      } else {
        showNotice("Failed to delete this episode.");
      }
    } catch {
      showNotice("Network error deleting episode.");
    }
  }, [authToken, fetchData, showNotice]);

  const filteredEdges = useMemo(
    () =>
      edges.filter(
        (edge) =>
          edge.fact.toLowerCase().includes(ledgerSearch.toLowerCase()) ||
          edge.name.toLowerCase().includes(ledgerSearch.toLowerCase()) ||
          edge.source_node_name.toLowerCase().includes(ledgerSearch.toLowerCase()) ||
          edge.target_node_name.toLowerCase().includes(ledgerSearch.toLowerCase()),
      ),
    [edges, ledgerSearch],
  );

  return {
    entities,
    edges,
    episodes,
    stats,
    loading,
    sagasList,
    communitiesList,
    runningSagas,
    buildingCommunities,
    lineageData,
    setLineageData,
    ledgerSearch,
    setLedgerSearch,
    retrievalCost,
    filteredEdges,
    fetchData,
    handleRunSagas,
    handleBuildCommunities,
    handleFetchLineage,
    handleDeleteEdge,
    handleInvalidateEdge,
    handleDeleteEpisode,
  };
}
