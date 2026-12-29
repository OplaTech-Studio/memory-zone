"use client";

import { useState, useCallback, useEffect, useMemo, useRef } from "react";
import { NO_CONNECTION, jwtFetch } from "@/lib/api";
import {
  describeRebuild,
  describeRefusal,
  describeResult,
  lookPause,
  type Rebuild,
  type RebuildJob,
} from "@/lib/communityRebuild";
import { latestRequest } from "@/lib/latestRequest";
import { finds } from "@/lib/marks";
import type { Community, MemoryEntity, MemoryFact, Episode, Stats, RetrievalCostMetrics } from "@/types";

// All facts are loaded, so that the filter finds what is there and the graph is whole: the server
// gives them in the order of their ids, and a part of them is a random one. Past this many a browser
// gets slow, and the page says how many are left out.
const FACTS_PER_REQUEST = 1000;
const EPISODES_PER_REQUEST = 100;
const MOST_REQUESTS = 5;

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
  /** Where the older episodes begin; null when all are on screen. */
  const [olderEpisodes, setOlderEpisodes] = useState<string | null>(null);
  const episodesShown = useRef(EPISODES_PER_REQUEST);
  /** null while they are not known, which is not the same as 0. The same for the sagas. */
  const [stats, setStats] = useState<Stats | null>(null);
  const [loading, setLoading] = useState(false);
  /** The facts or the episodes could not be loaded, which is not the same as having none. */
  const [failed, setFailed] = useState(false);

  const [sagasList, setSagasList] = useState<any[] | null>(null);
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
    episodesShown.current = EPISODES_PER_REQUEST;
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
    setStats(null);
    setEntities([]);
    setEdges([]);
    setEpisodes([]);
    setOlderEpisodes(null);
    setSagasList(null);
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
      calls: stats?.retrieval_calls ?? 0,
      perCall: stats?.retrieval_tokens_per_call ?? null,
      total: stats?.retrieval_tokens ?? 0,
    }),
    [stats],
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

  /** Shows the facts, newest first, and the entities they are about. A project with nothing on screen
   *  shows the first part at once. False when a part could not be loaded. */
  const fetchMemories = useCallback(async (signal: AbortSignal) => {
    const found = new Map<string, MemoryEntity>();
    const facts: MemoryFact[] = [];
    const nameOf = (uuid: string) => found.get(uuid)?.name || uuid;
    let next = "";
    for (let i = 1; i <= MOST_REQUESTS; i++) {
      const res = await jwtFetch(
        `/projects/${projectId}/memories?limit=${FACTS_PER_REQUEST}${next && `&cursor=${encodeURIComponent(next)}`}`,
        authToken,
        { signal },
      );
      if (!res.ok) return false;
      const data = await res.json();
      if (signal.aborted) return true;
      for (const e of data.entities ?? []) found.set(e.uuid, e);
      facts.push(...(data.edges ?? []));
      next = data.next_cursor;
      const last = !next || i === MOST_REQUESTS;
      if (i === 1 || last) {
        const nodes = [...found.values()];
        const named = facts
          .map((f) => ({
            ...f,
            source_node_name: nameOf(f.source_node_uuid),
            target_node_name: nameOf(f.target_node_uuid),
          }))
          .sort((a, b) => Number(a.created_at < b.created_at) - Number(a.created_at > b.created_at));
        setEntities((now) => (last || now.length === 0 ? nodes : now));
        setEdges((now) => (last || now.length === 0 ? named : now));
      }
      if (last) break;
    }
    return true;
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

    const loadStats = async () => {
      const res = await jwtFetch(`/projects/${projectId}/stats`, authToken, { signal });
      const body = res.ok ? await res.json() : null;
      if (signal.aborted) return;
      setStats(body && body.stats);
      if (!body) showNotice("Could not load the numbers of this project. Click Refresh at the top to try again.");
    };
    const loadMemories = async () => {
      if (!(await fetchMemories(signal)) && !signal.aborted) setFailed(true);
    };
    const loadEpisodes = async () => {
      // As many as are on screen: who went back to an older one and deleted it stays there.
      const res = await jwtFetch(`/projects/${projectId}/episodes?limit=${episodesShown.current}`, authToken, { signal });
      const body = res.ok ? await res.json() : null;
      if (signal.aborted) return;
      if (!body) return setFailed(true);
      setEpisodes(body.episodes || []);
      setOlderEpisodes(body.next_cursor ?? null);
    };

    try {
      // Together: the facts of a large project take several requests, and the rest need not wait.
      await Promise.all([loadStats(), loadMemories(), loadEpisodes(), fetchSagas(signal), fetchCommunities()]);
    } catch (err) {
      if (signal.aborted) return;
      setFailed(true);
      console.error("Error loading project data:", err);
      showNotice(NO_CONNECTION);
    } finally {
      if (!signal.aborted) setLoading(false);
    }
  }, [projectId, authToken, fetchMemories, fetchSagas, fetchCommunities, showNotice, load]);

  const loadOlderEpisodes = useCallback(async () => {
    if (!olderEpisodes) return;
    try {
      const res = await jwtFetch(
        `/projects/${projectId}/episodes?limit=${EPISODES_PER_REQUEST}&cursor=${encodeURIComponent(olderEpisodes)}`,
        authToken,
      );
      const body = res.ok ? await res.json() : null;
      if (open.current !== projectId) return;
      if (!body) return showNotice("Could not load older episodes. Try again.");
      setEpisodes((all) => {
        const known = new Set(all.map((e) => e.uuid)); // a refresh may have brought them meanwhile
        return [...all, ...body.episodes.filter((e: Episode) => !known.has(e.uuid))];
      });
      setOlderEpisodes(body.next_cursor ?? null);
      episodesShown.current = Math.min(1000, episodesShown.current + EPISODES_PER_REQUEST); // 1000: the server's limit
    } catch {
      showNotice(NO_CONNECTION);
    }
  }, [projectId, authToken, olderEpisodes, showNotice]);

  const handleRunSagas = useCallback(async () => {
    setRunningSagas(true);
    try {
      const res = await jwtFetch(`/projects/${projectId}/sagas/run`, authToken, { method: "POST" });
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
      const res = await jwtFetch(`/edges/${edgeUuid}/lineage`, authToken, { signal });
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

  /** Sends one change, says how it went, and returns whether it was done. */
  const change = useCallback(
    async (path: string, method: "DELETE" | "POST", done: string, failed: string): Promise<boolean> => {
      try {
        const res = await jwtFetch(path, authToken, { method });
        // Gone already, in another tab or by an agent: that is what was wanted.
        const ok = res.ok || (method === "DELETE" && res.status === 404);
        showNotice(ok ? done : failed);
        return ok;
      } catch {
        showNotice(NO_CONNECTION);
        return false;
      }
    },
    [authToken, showNotice],
  );

  // What was deleted leaves the list at once. To load everything anew may take a while.
  const handleDeleteEdge = useCallback(async (uuid: string) => {
    const done = await change(`/edges/${uuid}`, "DELETE", "Fact deleted.", "Could not delete this fact. Try again.");
    if (done) {
      setEdges((all) => all.filter((e) => e.uuid !== uuid));
      setStats((s) => s && { ...s, relationship_count: s.relationship_count - 1 });
      void fetchData();
    }
    return done;
  }, [change, fetchData]);

  const handleInvalidateEdge = useCallback(async (uuid: string) => {
    const done = await change(
      `/edges/${uuid}/invalidate`,
      "POST",
      "Fact marked as no longer true.",
      "Could not mark this fact as no longer true. Try again.",
    );
    if (done) void fetchData();
    return done;
  }, [change, fetchData]);

  const handleDeleteEpisode = useCallback(async (uuid: string) => {
    const done = await change(
      `/episodes/${uuid}`,
      "DELETE",
      "Episode deleted, with the facts first learned from it.",
      "Could not delete this episode. Try again.",
    );
    if (done) {
      setEpisodes((all) => all.filter((e) => e.uuid !== uuid));
      setStats((s) => s && { ...s, episode_count: s.episode_count - 1 });
      void fetchData();
    }
    return done;
  }, [change, fetchData]);

  const filteredEdges = useMemo(() => {
    if (!ledgerSearch.trim()) return edges;
    const fits = finds(ledgerSearch);
    return edges.filter((e) => [e.fact, e.name, e.source_node_name, e.target_node_name].some(fits));
  }, [edges, ledgerSearch]);

  return {
    entities,
    edges,
    episodes,
    stats,
    loading,
    failed,
    sagasList: projectId ? sagasList : [],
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
    hasOlderEpisodes: olderEpisodes !== null,
    loadOlderEpisodes,
    handleRunSagas,
    handleBuildCommunities,
    handleFetchLineage,
    handleDeleteEdge,
    handleInvalidateEdge,
    handleDeleteEpisode,
  };
}
