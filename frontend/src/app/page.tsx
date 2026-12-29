"use client";

import { useState, useEffect, useCallback, useRef } from "react";
import { Menu, RefreshCw, Search } from "lucide-react";

import Login from "@/components/Login";
import Sidebar, { NAV } from "@/components/Sidebar";
import ProjectSwitcher from "@/components/ProjectSwitcher";
import KnowledgeBase from "@/components/KnowledgeBase";
import CodeIndexView from "@/components/CodeIndexView";
import KpiCards from "@/components/KpiCards";
import GraphView from "@/components/GraphView";
import FactLedger from "@/components/FactLedger";
import RawEpisodes from "@/components/RawEpisodes";
import SagasView from "@/components/SagasView";
import CommunitiesView from "@/components/CommunitiesView";
import ProjectsPanel from "@/components/ProjectsPanel";
import ApiKeysPanel from "@/components/ApiKeysPanel";
import McpGuide from "@/components/McpGuide";
import LineageModal from "@/components/LineageModal";
import SearchOverlay from "@/components/SearchOverlay";
import OneTimeSecretModal from "@/components/OneTimeSecretModal";
import ToastNotification from "@/components/ToastNotification";

import { useAuth } from "@/hooks/useAuth";
import { useProjects } from "@/hooks/useProjects";
import { useDashboardData } from "@/hooks/useDashboardData";
import { useSearch } from "@/hooks/useSearch";
import { useApiKeys } from "@/hooks/useApiKeys";

import type { TabKey } from "@/types";

const NAV_ITEMS = NAV.flatMap((s) => s.items);
const VALID_TABS = new Set<TabKey>(NAV_ITEMS.map((i) => i.tab));

function readUrlTab(): TabKey | null {
  if (typeof window === "undefined") return null;
  const raw = new URLSearchParams(window.location.search).get("tab") as TabKey | null;
  return raw && VALID_TABS.has(raw) ? raw : null;
}

function readUrlProject(): string | null {
  if (typeof window === "undefined") return null;
  return new URLSearchParams(window.location.search).get("project");
}

function writeUrlState(tab: TabKey, projectId: string, push: boolean) {
  if (typeof window === "undefined") return;
  const url = new URL(window.location.href);
  url.searchParams.set("tab", tab);
  if (projectId) {
    url.searchParams.set("project", projectId);
  } else {
    url.searchParams.delete("project");
  }
  const next = `${url.pathname}${url.search}${url.hash}`;
  if (next === `${window.location.pathname}${window.location.search}${window.location.hash}`) return;
  if (push) {
    window.history.pushState(null, "", next);
  } else {
    window.history.replaceState(null, "", next);
  }
}

export default function Dashboard() {
  const [activeTab, setActiveTabState] = useState<TabKey>("graph");
  const [graphMode, setGraphMode] = useState<"2d" | "3d">("3d");
  const [projectId, setProjectIdState] = useState("");
  const [mobileNavOpen, setMobileNavOpen] = useState(false);
  const [refreshes, setRefreshes] = useState(0);
  const [notification, setNotification] = useState<string | null>(null);
  const searchRef = useRef<HTMLInputElement>(null);

  const setActiveTab = useCallback(
    (tab: TabKey) => {
      setActiveTabState(tab);
      writeUrlState(tab, projectId, true);
    },
    [projectId],
  );

  /** `push`: a step of its own for the Back button, when a person chose the project. */
  const setProjectId = useCallback(
    (id: string, push = false) => {
      setProjectIdState(id);
      localStorage.setItem("selected_project_id", id);
      // The address knows the tab before the state does: on load the project is chosen first.
      writeUrlState(readUrlTab() ?? activeTab, id, push);
    },
    [activeTab],
  );
  const openProject = useCallback((id: string) => setProjectId(id, true), [setProjectId]);

  // Sync initial tab/project from URL (falling back to localStorage) and honor browser Back/Forward.
  useEffect(() => {
    const syncFromBrowser = () => {
      const urlTab = readUrlTab();
      if (urlTab) setActiveTabState(urlTab);
      const urlProject = readUrlProject();
      const saved = urlProject ?? localStorage.getItem("selected_project_id");
      if (saved) setProjectIdState(saved);
    };
    const timer = window.setTimeout(syncFromBrowser, 0);
    const onPop = () => {
      const nextTab = readUrlTab();
      if (nextTab) setActiveTabState(nextTab);
      const nextProj = readUrlProject();
      if (nextProj !== null) setProjectIdState(nextProj);
    };
    window.addEventListener("popstate", onPop);
    return () => {
      window.clearTimeout(timer);
      window.removeEventListener("popstate", onPop);
    };
  }, []);

  const noticeTimer = useRef(0);
  const showNotice = useCallback((msg: string) => {
    window.clearTimeout(noticeTimer.current); // or the notice before would take this one away
    setNotification(msg);
    noticeTimer.current = window.setTimeout(() => setNotification(null), Math.max(5000, msg.length * 80));
  }, []);

  const auth = useAuth();
  const proj = useProjects(auth.token, showNotice);
  const data = useDashboardData(auth.token, projectId, showNotice);
  const search = useSearch(projectId, auth.token, data.entities);
  const apiKeys = useApiKeys(auth.token, showNotice);

  // Loads the projects, and opens the one of the address, the one that was open last, or the first.
  const loadProjects = async () => {
    const projects = await proj.fetchProjects();
    if (!projects) return;
    const preferred = readUrlProject() ?? localStorage.getItem("selected_project_id") ?? "";
    const valid = projects.find((p) => p.id === preferred) ?? projects[0];
    if (preferred && valid?.id !== preferred) {
      const gone = proj.projects.find((p) => p.id === preferred)?.name ?? preferred;
      showNotice(`The project “${gone}” is not there any more.${valid ? ` This is “${valid.name}”.` : ""}`);
    }
    if ((valid?.id ?? "") !== projectId) setProjectId(valid?.id ?? "");
  };

  useEffect(() => {
    if (auth.token) {
      void apiKeys.fetchApiKeys();
      void loadProjects();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [auth.token, apiKeys.fetchApiKeys, proj.fetchProjects]);

  useEffect(() => {
    if (auth.token && projectId) {
      data.fetchData();
    }
  }, [auth.token, projectId, data.fetchData]);

  // One button for every page. The views that load for themselves get the number of clicks: to
  // mount them anew would end an upload that is going on.
  const refresh = () => {
    void data.fetchData();
    void loadProjects();
    void apiKeys.fetchApiKeys();
    setRefreshes((n) => n + 1);
  };

  // What a browser tab, a bookmark and the history of the Back button are called.
  const view = NAV_ITEMS.find((i) => i.tab === activeTab)!;
  const projectName = proj.projects.find((p) => p.id === projectId)?.name;
  useEffect(() => {
    document.title = auth.token ? [view.label, projectName, "Memory Zone"].filter(Boolean).join(" · ") : "Memory Zone";
  }, [auth.token, view.label, projectName]);

  // Cmd/Ctrl+K focuses global memory search from anywhere.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        searchRef.current?.focus();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  if (!auth.ready) return null;
  if (!auth.token) {
    return (
      <Login
        handleLogin={auth.handleLogin}
        loginUsername={auth.loginUsername}
        setLoginUsername={auth.setLoginUsername}
        loginPassword={auth.loginPassword}
        setLoginPassword={auth.setLoginPassword}
        loginError={auth.loginError}
      />
    );
  }

  const isGraph = activeTab === "graph";
  const loading = data.loading || proj.listState === "loading";
  const failed = data.failed || proj.listState === "failed";
  const factsNotLoaded = (data.stats?.relationship_count ?? 0) - data.edges.length;
  const showMetricsBar = activeTab === "memories" && !failed;

  return (
    <div className="h-screen bg-canvas text-ink font-sans overflow-hidden">
      <ToastNotification message={notification} raised={isGraph} />

      {apiKeys.oneTimeSecret && (
        <OneTimeSecretModal
          oneTimeSecret={apiKeys.oneTimeSecret}
          copied={apiKeys.copied}
          onCopy={apiKeys.handleCopyToClipboard}
          onClose={() => apiKeys.setOneTimeSecret(null)}
        />
      )}

      <SearchOverlay
        showSearchResults={search.showSearchResults}
        setShowSearchResults={search.setShowSearchResults}
        globalSearchQuery={search.globalSearchQuery}
        setGlobalSearchQuery={search.setGlobalSearchQuery}
        searchType={search.searchType}
        setSearchType={search.setSearchType}
        startDate={search.startDate}
        setStartDate={search.setStartDate}
        endDate={search.endDate}
        setEndDate={search.setEndDate}
        handleGlobalSearch={search.handleGlobalSearch}
        searching={search.searching}
        searchResults={search.searchResults}
        foundFacts={search.foundFacts}
        searchError={search.searchError}
        hybridResults={search.hybridResults}
        contextBlock={search.contextBlock}
        contextBudget={search.contextBudget}
        handleFetchLineage={data.handleFetchLineage}
      />

      <Sidebar
        activeTab={activeTab}
        setActiveTab={setActiveTab}
        username={auth.username}
        handleLogout={auth.handleLogout}
        mobileOpen={mobileNavOpen}
        onCloseMobile={() => setMobileNavOpen(false)}
      />

      <div className="relative h-screen flex flex-col lg:pl-[224px]">
        {/* On a phone the search takes a row of its own; beside the project it would push Refresh out of sight. */}
        <header className="sm:h-12 shrink-0 flex flex-wrap sm:flex-nowrap items-center gap-x-3 gap-y-2 px-4 py-2 sm:py-0 border-b border-line bg-panel z-20">
          <button
            type="button"
            onClick={() => setMobileNavOpen(true)}
            aria-label="Open navigation"
            className="lg:hidden size-8 flex items-center justify-center rounded-lg border border-line bg-panel-2 text-muted hover:text-ink transition-colors cursor-pointer shrink-0"
          >
            <Menu className="w-4 h-4" />
          </button>

          <ProjectSwitcher
            projects={proj.projects}
            projectId={projectId}
            setProjectId={openProject}
            onCreateProject={proj.createProject}
            loadFailed={proj.listState === "failed"}
          />
          <span aria-hidden="true" className="hidden sm:inline text-faint text-sm">/</span>
          <div className="min-w-0 hidden sm:flex items-baseline gap-2.5">
            <h1 className="text-[13px] font-semibold text-ink truncate">{view.label}</h1>
            <p className="text-xs text-muted truncate hidden xl:block">{view.hint}</p>
          </div>

          <div className="contents sm:flex ml-auto items-center gap-2">
            <form onSubmit={search.handleGlobalSearch} className="relative order-last sm:order-none w-full sm:w-64 md:w-72">
              <Search
                aria-hidden="true"
                className="absolute left-2.5 top-1/2 -translate-y-1/2 h-3.5 w-3.5 text-muted pointer-events-none"
              />
              <input
                ref={searchRef}
                type="search"
                aria-label="Search memory"
                value={search.globalSearchQuery}
                onChange={(e) => search.setGlobalSearchQuery(e.target.value)}
                placeholder="Search memory…"
                className="block w-full h-8 pl-8 pr-14 rounded-lg border border-line bg-panel-2 text-xs text-ink focus:border-line-strong focus:bg-panel transition-colors"
              />
              <kbd
                aria-hidden="true"
                className="hidden sm:inline-block absolute right-2 top-1/2 -translate-y-1/2 text-[10px] font-mono text-muted border border-line-strong rounded px-1 py-0.5 leading-none"
              >
                {/Mac|iPhone|iPad/.test(navigator.platform) ? "⌘K" : "Ctrl K"}
              </kbd>
            </form>
            <button
              type="button"
              onClick={refresh}
              aria-label="Refresh"
              title="Refresh"
              className="ml-auto sm:ml-0 size-8 flex items-center justify-center rounded-lg border border-line bg-panel-2 hover:border-line-strong text-muted hover:text-ink transition-colors cursor-pointer shrink-0"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${data.loading ? "animate-spin motion-reduce:animate-none text-ink" : ""}`} />
            </button>
          </div>
        </header>

        {isGraph ? (
          <main className="flex-1 min-h-0">
            <GraphView
              graphMode={graphMode}
              setGraphMode={setGraphMode}
              entities={data.entities}
              edges={data.edges}
              handleFetchLineage={data.handleFetchLineage}
              notLoaded={factsNotLoaded}
              loading={loading}
              failed={failed}
            >
              <KpiCards stats={data.stats} retrievalCost={data.retrievalCost} overlay />
            </GraphView>
          </main>
        ) : (
          <main className="flex-1 min-h-0 overflow-y-auto bg-canvas">
            <div className="mx-auto max-w-6xl px-4 sm:px-6 py-6 space-y-5">
              {/* What the header has no room for on a narrow window. */}
              <div className="xl:hidden">
                <h1 className="sm:hidden text-sm font-semibold text-ink">{view.label}</h1>
                <p className="text-xs text-muted">{view.hint}</p>
              </div>

              {showMetricsBar && <KpiCards stats={data.stats} retrievalCost={data.retrievalCost} />}

              {activeTab === "memories" && (
                <FactLedger
                  ledgerSearch={data.ledgerSearch}
                  setLedgerSearch={data.setLedgerSearch}
                  filteredEdges={data.filteredEdges}
                  handleFetchLineage={data.handleFetchLineage}
                  handleDeleteEdge={data.handleDeleteEdge}
                  handleInvalidateEdge={data.handleInvalidateEdge}
                  notListed={factsNotLoaded}
                  loading={loading}
                  failed={failed}
                />
              )}

              {activeTab === "episodes" && (
                <RawEpisodes
                  episodes={data.episodes}
                  handleDeleteEpisode={data.handleDeleteEpisode}
                  total={data.stats?.episode_count}
                  loadOlder={data.hasOlderEpisodes ? data.loadOlderEpisodes : undefined}
                  loading={loading}
                  failed={failed}
                />
              )}

              {activeTab === "knowledge" && <KnowledgeBase refreshKey={refreshes} projectId={projectId} token={auth.token} />}

              {activeTab === "code" && (
                <CodeIndexView
                  refreshKey={refreshes}
                  token={auth.token}
                  projects={proj.projects}
                  activeProjectId={projectId}
                  onOpenConnect={() => setActiveTab("keys")}
                  showNotice={showNotice}
                />
              )}

              {activeTab === "keys" && (
                <div className="grid grid-cols-1 lg:grid-cols-2 gap-5 items-start">
                  <ApiKeysPanel
                    newKeyName={apiKeys.newKeyName}
                    setNewKeyName={apiKeys.setNewKeyName}
                    handleGenerateKey={apiKeys.handleGenerateKey}
                    apiKeys={apiKeys.apiKeys}
                    handleRevokeKey={apiKeys.handleRevokeKey}
                    creating={apiKeys.creating}
                    loadFailed={apiKeys.loadFailed}
                  />
                  <McpGuide dashboardApiKey={apiKeys.oneTimeSecret ?? ""} projectId={projectId} />
                </div>
              )}

              {activeTab === "sagas" && (
                <SagasView
                  handleRunSagas={data.handleRunSagas}
                  runningSagas={data.runningSagas}
                  sagasList={data.sagasList}
                  loading={loading}
                />
              )}

              {activeTab === "communities" && (
                <CommunitiesView
                  key={projectId}
                  projectId={projectId}
                  communitiesList={data.communitiesList}
                  loading={loading}
                  rebuild={data.rebuild}
                  handleBuildCommunities={data.handleBuildCommunities}
                />
              )}

              {activeTab === "projects" && (
                <ProjectsPanel
                  projects={proj.projects}
                  projectId={projectId}
                  setProjectId={openProject}
                  createProject={proj.createProject}
                  renameProject={proj.renameProject}
                  flushProject={proj.flushProject}
                  deleteProject={proj.deleteProject}
                  showNotice={showNotice}
                  refresh={refresh}
                  loadFailed={proj.listState === "failed"}
                />
              )}
            </div>
          </main>
        )}
      </div>

      <LineageModal lineageData={data.lineageData} setLineageData={data.setLineageData} />
    </div>
  );
}
