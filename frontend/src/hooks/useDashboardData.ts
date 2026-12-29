"use client";

import { useState, useCallback, useEffect, useMemo, useRef } from "react";
import { API_BASE, NO_CONNECTION, jwtFetch } from "@/lib/api";
import {
  describeRebuild,
  describeRefusal,
  describeResult,
  lookPause,
  type Rebuild,
  type RebuildJob,
} from "@/lib/communityRebuild";
import { latestRequest } from "@/lib/latestRequest";
import type { Community, MemoryEntity, MemoryFact, Episode, Stats, RetrievalCostMetrics } from "@/types";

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

/** A look at the rebuild that takes longer than this counts as unanswered. */
const LOOK_TIMEOUT_MS = 20_000;

/** Where the browser keeps the job of a running rebuild, so a reload or a detour finds it again. */
const rebuildKey = (projectId: string) => `community_rebuild:${projectId}`;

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
  /** The facts or the episodes could not be loaded, which is not the same as having none. */
  const [failed, setFailed] = useState(false);

  const [sagasList, setSagasList] = useState<any[]>([]);
  const [runningSagas, setRunningSagas] = useState(false);
  // By project, so an answer that arrives after a switch lands where it belongs. A list that
  // could not be loaded is null, which is not "none".
  const [communities, setCommunities] = useState<Record<string, Community[] | null>>({});
  const [rebuilds, setRebuilds] = useState<Record<string, Rebuild | undefined>>({});
  const [rebuildLooks, setRebuildLooks] = useState(0);

  const [lineageData, setLineageData] = useState<{
    edge: any;
    episodes: any[];
  } | null>(null);

  const [ledgerSearch, setLedgerSearch] = useState("");

  // The last one asked for is shown, whichever answers last: after a switch the numbers and facts
  // of the project before could otherwise stand under the name of the new one.
  const [load] = useState(latestRequest);
  const [lineage] = useState(latestRequest);
  const open = useRef(projectId);
  useEffect(() => {
    open.current = projectId;
    return () => {
      load.cancel();
      lineage.cancel();
    };
  }, [projectId, load, lineage]);

  // What belongs to one project goes with it, also when none is open after it: the last one may
  // have been deleted.
  const [openIn, setOpenIn] = useState(projectId);
  if (openIn !== projectId) {
    setOpenIn(projectId);
    setStats(EMPTY_STATS);
    setEntities([]);
    setEdges([]);
    setEpisodes([]);
    setSagasList([]);
    setLineageData(null);
    setFailed(false);
    setLoading(projectId !== ""); // the page asks for it right after this
  }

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

  const fetchSagas = useCallback(async (signal: AbortSignal) => {
    try {
      const res = await jwtFetch(`/projects/${projectId}/sagas`, authToken, { signal });
      const list = res.ok ? (await res.json()).sagas || [] : null;
      if (list && !signal.aborted) setSagasList(list);
    } catch (err) {
      if (!signal.aborted) console.error("Error loading sagas:", err);
    }
  }, [projectId, authToken]);

  /** Loads the communities and returns how many there are, or null when they cannot be loaded. */
  const fetchCommunities = useCallback(async (): Promise<number | null> => {
    let list: Community[] | null = null;
    try {
      const res = await jwtFetch(`/projects/${projectId}/communities`, authToken);
      if (res.ok) list = (await res.json()).communities || [];
    } catch (err) {
      console.error("Error loading communities:", err);
    }
    setCommunities((all) => ({ ...all, [projectId]: list }));
    return list && list.length;
  }, [projectId, authToken]);

  const fetchData = useCallback(async () => {
    // Asked for by something that was started before the project was changed, and took a while.
    if (!authToken || !projectId || open.current !== projectId) return;

    const signal = load.start();
    setLoading(true);
    setFailed(false);
    // How a rebuild ended was said about the list that is loaded anew now. One that is still
    // looked for has its job in the browser.
    if (!localStorage.getItem(rebuildKey(projectId))) {
      setRebuilds((all) => ({ ...all, [projectId]: undefined }));
    }
    const init = { headers: { Authorization: `Bearer ${authToken}` }, signal };

    try {
      const statsRes = await fetch(`${API_BASE}/projects/${projectId}/stats`, init);
      if (statsRes.ok) {
        const data = await statsRes.json();
        if (signal.aborted) return;
        setStats(data.stats);
      } else {
        setStats(EMPTY_STATS);
        showNotice("Could not load the numbers of this project. Click Refresh at the top to try again.");
      }

      const memRes = await fetch(`${API_BASE}/projects/${projectId}/memories`, init);
      if (memRes.ok) {
        const data = await memRes.json();
        if (signal.aborted) return;
        const entitiesList = data.entities || [];
        const entityMap = new Map(entitiesList.map((e: any) => [e.uuid, e.name]));
        const mappedEdges = (data.edges || []).map((edge: any) => ({
          ...edge,
          source_node_name: entityMap.get(edge.source_node_uuid) || edge.source_node_uuid,
          target_node_name: entityMap.get(edge.target_node_uuid) || edge.target_node_uuid,
        }));
        setEntities(entitiesList);
        setEdges(mappedEdges);
      } else {
        setFailed(true);
      }

      const epRes = await fetch(`${API_BASE}/projects/${projectId}/episodes`, init);
      if (epRes.ok) {
        const data = await epRes.json();
        if (signal.aborted) return;
        setEpisodes(data.episodes || []);
      } else {
        setFailed(true);
      }

      await fetchSagas(signal);
      await fetchCommunities();
    } catch (err) {
      if (signal.aborted) return;
      setFailed(true);
      console.error("Error loading project data:", err);
      showNotice(NO_CONNECTION);
    } finally {
      if (!signal.aborted) setLoading(false);
    }
  }, [projectId, authToken, fetchSagas, fetchCommunities, showNotice, load]);

  const handleRunSagas = useCallback(async () => {
    setRunningSagas(true);
    try {
      const res = await fetch(`${API_BASE}/projects/${projectId}/sagas/run`, {
        method: "POST",
        headers: { Authorization: `Bearer ${authToken}` },
      });
      if (res.ok) {
        const data = await res.json();
        showNotice(
          data.total > 0
            ? `Sagas with a summary: ${data.summarized} of ${data.total}.`
            : "There are no sagas to summarize yet.",
        );
        fetchData();
      } else {
        showNotice("Could not summarize the sagas. Try again in a few minutes.");
      }
    } catch {
      showNotice(NO_CONNECTION);
    } finally {
      setRunningSagas(false);
    }
  }, [projectId, authToken, fetchData, showNotice]);

  // Follows the rebuild of the project on screen, whichever tab is open, until it is over or
  // there is no point in going on. Leaving the project or signing out ends it; coming back
  // finds the job again.
  useEffect(() => {
    const jobId = authToken && projectId ? localStorage.getItem(rebuildKey(projectId)) : null;
    if (!jobId) return;
    const left = new AbortController();
    void (async () => {
      const began = Date.now();
      let misses = 0;
      while (!left.signal.aborted) {
        let job: RebuildJob | "gone" | null = null;
        try {
          const res = await jwtFetch(`/memory/jobs/${jobId}`, authToken, {
            signal: AbortSignal.any([left.signal, AbortSignal.timeout(LOOK_TIMEOUT_MS)]),
          });
          if (res.ok) job = (await res.json()).job;
          else if (res.status === 404) job = "gone";
        } catch {
          // No answer, which describeRebuild counts.
        }
        if (left.signal.aborted) return;
        misses = job ? 0 : misses + 1;

        const waited = Date.now() - began;
        let rebuild = describeRebuild(job, waited, misses);
        if (rebuild.phase === "done" || rebuild.phase === "failed") {
          localStorage.removeItem(rebuildKey(projectId));
          const found = await fetchCommunities();
          if (rebuild.phase === "done") rebuild = describeResult(found);
        }
        setRebuilds((all) => ({ ...all, [projectId]: rebuild }));
        if (rebuild.phase !== "working") return;
        await new Promise((resolve) => setTimeout(resolve, lookPause(waited)));
      }
    })();
    return () => left.abort();
  }, [authToken, projectId, fetchCommunities, rebuildLooks]);

  const handleBuildCommunities = useCallback(async () => {
    const say = (rebuild: Rebuild) => setRebuilds((all) => ({ ...all, [projectId]: rebuild }));
    say({ phase: "working", text: "Asking the server…" });
    // A rebuild that may still be going on is looked at again, not started twice.
    if (!localStorage.getItem(rebuildKey(projectId))) {
      try {
        const res = await jwtFetch(`/projects/${projectId}/communities/build`, authToken, { method: "POST" });
        const body = await res.json().catch(() => ({}));
        if (!res.ok) {
          say(describeRefusal(res.status, body.detail));
          return;
        }
        localStorage.setItem(rebuildKey(projectId), body.job_id);
      } catch {
        say({ phase: "failed", text: NO_CONNECTION });
        return;
      }
    }
    setRebuildLooks((n) => n + 1);
  }, [projectId, authToken]);

  const handleFetchLineage = useCallback(async (edgeUuid: string) => {
    const signal = lineage.start();
    try {
      const res = await fetch(`${API_BASE}/edges/${edgeUuid}/lineage`, {
        headers: { Authorization: `Bearer ${authToken}` },
        signal,
      });
      const data = res.ok ? await res.json() : null;
      if (signal.aborted) return;
      if (data) {
        setLineageData({ edge: data.edge, episodes: data.episodes });
      } else {
        showNotice("Could not load where this comes from. Try again.");
      }
    } catch {
      if (!signal.aborted) showNotice(NO_CONNECTION);
    }
  }, [authToken, showNotice, lineage]);

  const handleDeleteEdge = useCallback(async (uuid: string) => {
    try {
      const res = await fetch(`${API_BASE}/edges/${uuid}`, {
        method: "DELETE",
        headers: { Authorization: `Bearer ${authToken}` },
      });
      if (res.ok) {
        showNotice("Fact deleted.");
        fetchData();
      } else {
        showNotice("Could not delete this fact. Try again.");
      }
    } catch {
      showNotice(NO_CONNECTION);
    }
  }, [authToken, fetchData, showNotice]);

  const handleInvalidateEdge = useCallback(async (uuid: string) => {
    try {
      const res = await fetch(`${API_BASE}/edges/${uuid}/invalidate`, {
        method: "POST",
        headers: { Authorization: `Bearer ${authToken}` },
      });
      if (res.ok) {
        showNotice("Fact marked as no longer true.");
        fetchData();
      } else {
        showNotice("Could not mark this fact as no longer true. Try again.");
      }
    } catch {
      showNotice(NO_CONNECTION);
    }
  }, [authToken, fetchData, showNotice]);

  const handleDeleteEpisode = useCallback(async (uuid: string) => {
    try {
      const res = await fetch(`${API_BASE}/episodes/${uuid}`, {
        method: "DELETE",
        headers: { Authorization: `Bearer ${authToken}` },
      });
      if (res.ok) {
        showNotice("Episode deleted, with the facts first learned from it.");
        fetchData();
      } else {
        showNotice("Could not delete this episode. Try again.");
      }
    } catch {
      showNotice(NO_CONNECTION);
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
    failed,
    sagasList,
    communitiesList: projectId ? (communities[projectId] ?? null) : [],
    rebuild: rebuilds[projectId],
    runningSagas,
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
