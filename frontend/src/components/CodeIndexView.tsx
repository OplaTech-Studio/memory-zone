"use client";

import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ChangeEvent,
  type FormEvent,
} from "react";
import {
  AlertCircle,
  Check,
  Copy,
  FileCode2,
  FolderGit2,
  FolderUp,
  GitBranch,
  Loader2,
  PanelLeftClose,
  PanelLeftOpen,
  RefreshCw,
  Search,
  Trash2,
} from "lucide-react";

import { jwtFetch } from "@/lib/api";
import {
  deriveFolderTreeId,
  normalizePickedCodePath,
  shouldIndexSourcePath,
} from "@/lib/codeFolderFilter";
import { TOKEN_CLASS, tokenizeCodeLine } from "@/lib/highlightCode";
import type { Project } from "@/types";
import CodeGraphPanel from "./CodeGraphPanel";
import ConfirmDialog from "./ConfirmDialog";

interface CodeTreeSummary {
  repo_key: string;
  tree_id: string;
  root_hash: string;
  file_count: number;
  chunk_total: number;
  pending_files: number;
  embedding_model: string;
  embedding_dim: number;
  updated_at: string | null;
}

interface CodeRepoGroup {
  repo_key: string;
  tree_count: number;
  file_count: number;
  chunk_total: number;
  pending_files: number;
  updated_at: string | null;
  trees: CodeTreeSummary[];
}

interface CodeReposResponse {
  repos: CodeRepoGroup[];
  totals: {
    repo_count: number;
    tree_count: number;
    file_count: number;
    chunk_total: number;
    pending_files: number;
  };
}

interface IndexedFileRow {
  rel_path: string;
  sha256: string;
  language: string;
  chunk_count: number;
  embedded: boolean;
  embedding_model: string;
  updated_at: string | null;
}

interface CodeFilesResponse {
  repo_key: string;
  tree_id: string;
  total: number;
  limit: number;
  offset: number;
  files: IndexedFileRow[];
}

interface CodeSearchHit {
  rel_path: string;
  symbol_name: string;
  symbol_kind: string;
  start_line: number;
  end_line: number;
  content: string;
  score: number;
  channels: string[];
}

interface CodeIndexViewProps {
  token: string | null;
  projects: Project[];
  activeProjectId: string;
  onOpenConnect: () => void;
  showNotice: (msg: string) => void;
}

function formatWhen(iso: string | null): string {
  if (!iso) return "—";
  const d = new Date(iso.endsWith("Z") ? iso : `${iso}Z`);
  return Number.isNaN(d.getTime()) ? "—" : d.toLocaleString();
}

function HighlightedSnippet({
  content,
  pathOrLang,
  startLine,
}: {
  content: string;
  pathOrLang: string;
  startLine: number;
}) {
  const lines = content.replace(/\r\n/g, "\n").split("\n");
  const maxDigits = String(startLine + lines.length - 1).length;
  return (
    <pre className="py-3 bg-canvas text-[11px] leading-[1.6] font-mono overflow-x-auto max-h-72">
      <code>
        {lines.map((line, i) => {
          const tokens = tokenizeCodeLine(line, pathOrLang);
          return (
            <div key={i} className="flex px-3.5 hover:bg-panel-2/40">
              <span
                aria-hidden="true"
                className="select-none text-faint text-right pr-3.5 shrink-0 tabular-nums"
                style={{ minWidth: `${maxDigits + 2}ch` }}
              >
                {startLine + i}
              </span>
              <span className="whitespace-pre">
                {tokens.length === 0
                  ? "\u00a0"
                  : tokens.map((tok, ti) => (
                      <span key={ti} className={TOKEN_CLASS[tok.kind]}>
                        {tok.text}
                      </span>
                    ))}
              </span>
            </div>
          );
        })}
      </code>
    </pre>
  );
}

export default function CodeIndexView({
  token,
  projects,
  activeProjectId,
  onOpenConnect,
  showNotice,
}: CodeIndexViewProps) {
  const [data, setData] = useState<CodeReposResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const [selected, setSelected] = useState<{ repoKey: string; treeId: string } | null>(null);
  const projectRef = useRef(activeProjectId);
  const [detailTab, setDetailTab] = useState<"search" | "graph" | "files">("search");
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);

  // Browser local-folder indexing state
  const folderInputRef = useRef<HTMLInputElement | null>(null);
  const [indexingProgress, setIndexingProgress] = useState<string | null>(null);

  useEffect(() => {
    const el = folderInputRef.current;
    if (el) {
      el.setAttribute("webkitdirectory", "");
      el.setAttribute("directory", "");
    }
  }, []);

  // Search state
  const [query, setQuery] = useState("");
  const [pathPrefix, setPathPrefix] = useState("");
  const [searching, setSearching] = useState(false);
  const [searchError, setSearchError] = useState<string | null>(null);
  const [hits, setHits] = useState<CodeSearchHit[] | null>(null);
  const [copiedKey, setCopiedKey] = useState<string | null>(null);

  // Files manifest state
  const [fileFilter, setFileFilter] = useState("");
  const [filesData, setFilesData] = useState<CodeFilesResponse | null>(null);
  const [loadingFiles, setLoadingFiles] = useState(false);
  const [filesError, setFilesError] = useState<string | null>(null);

  // Delete confirmation
  const [confirmDelete, setConfirmDelete] = useState<
    | { kind: "tree"; repoKey: string; treeId: string; label: string }
    | { kind: "repo"; repoKey: string; label: string }
    | null
  >(null);
  const [deleting, setDeleting] = useState(false);

  const projectById = useMemo(() => {
    const map = new Map<string, Project>();
    for (const p of projects) map.set(p.id, p);
    return map;
  }, [projects]);

  const repoLabel = useCallback(
    (repoKey: string) => projectById.get(repoKey)?.name ?? repoKey,
    [projectById],
  );

  const loadRepos = useCallback(async () => {
    if (!token) return;
    try {
      // Scope to the selected project: a code checkout belongs to the project whose id is its repo_key.
      const scope = activeProjectId ? `?repo_key=${encodeURIComponent(activeProjectId)}` : "";
      const res = await jwtFetch(`/code/repos${scope}`, token);
      // A slower answer for a project the user already switched away from is dropped.
      if (projectRef.current !== activeProjectId) return;
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        setError(body.detail || `Failed to load code index (${res.status}).`);
        return;
      }
      const next: CodeReposResponse = await res.json();
      if (projectRef.current !== activeProjectId) return;
      setData(next);
      setError(null);

      setSelected((prev) => {
        if (
          prev &&
          next.repos.some(
            (r) => r.repo_key === prev.repoKey && r.trees.some((t) => t.tree_id === prev.treeId),
          )
        ) {
          return prev;
        }
        const preferredRepo = next.repos[0];
        const firstTree = preferredRepo?.trees[0];
        return preferredRepo && firstTree
          ? { repoKey: preferredRepo.repo_key, treeId: firstTree.tree_id }
          : null;
      });
    } catch {
      setError("Could not reach the server to load synced code checkouts.");
    } finally {
      if (projectRef.current === activeProjectId) setLoading(false);
    }
  }, [token, activeProjectId]);

  // Switching projects must not leave the previous project's checkout, search hits or files on screen.
  const [shownProject, setShownProject] = useState(activeProjectId);
  if (shownProject !== activeProjectId) {
    setShownProject(activeProjectId);
    setData(null);
    setLoading(true);
    setSelected(null);
    setHits(null);
    setFilesData(null);
  }
  useEffect(() => {
    projectRef.current = activeProjectId;
  }, [activeProjectId]);

  useEffect(() => {
    if (!token) return;
    (async () => {
      await loadRepos();
    })();
  }, [token, loadRepos]);

  const fetchFiles = useCallback(
    async (repoKey: string, treeId: string, q: string) => {
      if (!token) return;
      setLoadingFiles(true);
      setFilesError(null);
      try {
        const params = new URLSearchParams({ limit: "500" });
        if (q.trim()) params.set("q", q.trim());
        const res = await jwtFetch(
          `/code/${encodeURIComponent(repoKey)}/${encodeURIComponent(treeId)}/files?${params}`,
          token,
        );
        if (!res.ok) {
          const body = await res.json().catch(() => ({}));
          setFilesError(body.detail || `Failed to load files (${res.status}).`);
          return;
        }
        setFilesData(await res.json());
      } catch {
        setFilesError("Could not load file manifest.");
      } finally {
        setLoadingFiles(false);
      }
    },
    [token],
  );

  useEffect(() => {
    if (detailTab !== "files" || !selected || !token) return;
    let active = true;
    const timer = window.setTimeout(() => {
      if (active) void fetchFiles(selected.repoKey, selected.treeId, fileFilter);
    }, 150);
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [detailTab, selected, fileFilter, token, fetchFiles]);

  const selectedTree = useMemo(() => {
    if (!data || !selected) return null;
    const repo = data.repos.find((r) => r.repo_key === selected.repoKey);
    return repo?.trees.find((t) => t.tree_id === selected.treeId) ?? null;
  }, [data, selected]);

  const handleSelectTree = (repoKey: string, treeId: string) => {
    setSelected({ repoKey, treeId });
    setHits(null);
    setSearchError(null);
    setFilesData(null);
    setFilesError(null);
  };

  const handleSearch = async (e: FormEvent) => {
    e.preventDefault();
    if (!token || !selected || !query.trim()) return;
    setSearching(true);
    setSearchError(null);
    try {
      const res = await jwtFetch("/code/search", token, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          repo_key: selected.repoKey,
          tree_id: selected.treeId,
          query: query.trim(),
          path_prefix: pathPrefix.trim(),
          limit: 12,
        }),
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        setSearchError(body.detail || `Search failed (${res.status}).`);
        return;
      }
      const body = await res.json();
      setHits(body.hits ?? []);
    } catch {
      setSearchError("Could not reach code search endpoint.");
    } finally {
      setSearching(false);
    }
  };

  const handleFolderPicked = async (e: ChangeEvent<HTMLInputElement>) => {
    const picked = Array.from(e.target.files ?? []);
    e.target.value = "";
    if (!token || picked.length === 0) return;

    const repoKey = activeProjectId || "default";
    const firstRel = picked[0]?.webkitRelativePath || picked[0]?.name || "folder";
    const folderName = firstRel.split("/")[0] || "folder";
    const treeId = deriveFolderTreeId(repoKey, folderName);

    const eligible: { file: File; relPath: string }[] = [];
    let skipped = 0;
    for (const file of picked) {
      const relPath = normalizePickedCodePath(file.webkitRelativePath, file.name);
      if (shouldIndexSourcePath(relPath, file.size).ok) {
        eligible.push({ file, relPath });
      } else {
        skipped++;
      }
    }

    if (eligible.length === 0) {
      showNotice(`No indexable source files found in "${folderName}" (${skipped} skipped).`);
      return;
    }

    setIndexingProgress(`Reading 0/${eligible.length} files…`);
    try {
      const BATCH_FILES = 60;
      const MAX_BATCH_CHARS = 3_500_000;
      let sent = 0;
      let batchIndex = 0;
      let batch: { rel_path: string; content: string }[] = [];
      let batchChars = 0;
      const allValidPaths = new Set(eligible.map((x) => x.relPath));

      // On re-upload of the same folder, compute stale server files to delete on the final batch.
      let existingPaths: string[] = [];
      const existingRes = await jwtFetch(
        `/code/${encodeURIComponent(repoKey)}/${encodeURIComponent(treeId)}/files?limit=2000`,
        token,
      );
      if (existingRes.ok) {
        const exBody: CodeFilesResponse = await existingRes.json();
        existingPaths = exBody.files.map((f) => f.rel_path).filter((p) => !allValidPaths.has(p));
      }

      const flushBatch = async (isFinal: boolean) => {
        if (batch.length === 0 && (!isFinal || existingPaths.length === 0)) return;
        batchIndex++;
        setIndexingProgress(`Indexing ${sent}/${eligible.length} files…`);
        const res = await jwtFetch("/code/index-files", token, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            repo_key: repoKey,
            tree_id: treeId,
            files: batch,
            deleted_paths: isFinal ? existingPaths : [],
            replace_all: batchIndex === 1 && isFinal,
          }),
        });
        if (!res.ok) {
          const body = await res.json().catch(() => ({}));
          throw new Error(body.detail || `Indexing failed (${res.status}).`);
        }
        batch = [];
        batchChars = 0;
      };

      for (const { file, relPath } of eligible) {
        const content = await file.text();
        if (
          batch.length >= BATCH_FILES ||
          (batch.length > 0 && batchChars + content.length > MAX_BATCH_CHARS)
        ) {
          await flushBatch(false);
        }
        batch.push({ rel_path: relPath, content });
        batchChars += content.length;
        sent++;
      }
      await flushBatch(true);

      await loadRepos();
      setSelected({ repoKey, treeId });
      setDetailTab("graph");
      showNotice(
        `Indexed ${eligible.length} source file(s) from "${folderName}" into project "${repoLabel(repoKey)}"` +
          (skipped > 0 ? ` (${skipped} ignored/binary skipped).` : "."),
      );
    } catch (err) {
      showNotice(err instanceof Error ? err.message : "Failed to index local folder.");
    } finally {
      setIndexingProgress(null);
    }
  };

  const handleCopy = (key: string, text: string) => {
    navigator.clipboard?.writeText(text);
    setCopiedKey(key);
    window.setTimeout(() => setCopiedKey((cur) => (cur === key ? null : cur)), 1800);
  };

  const handleConfirmDelete = async () => {
    if (!confirmDelete || !token) return;
    setDeleting(true);
    try {
      const path =
        confirmDelete.kind === "tree"
          ? `/code/${encodeURIComponent(confirmDelete.repoKey)}/${encodeURIComponent(confirmDelete.treeId)}`
          : `/code/${encodeURIComponent(confirmDelete.repoKey)}`;
      const res = await jwtFetch(path, token, { method: "DELETE" });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        showNotice(body.detail || `Delete failed (${res.status}).`);
        return;
      }
      const body = await res.json().catch(() => ({}));
      showNotice(
        `Removed ${body.deleted_files ?? 0} file(s) and ${body.deleted_chunks ?? 0} chunk(s) from ${confirmDelete.label}.`,
      );
      setHits(null);
      setFilesData(null);
      await loadRepos();
    } finally {
      setDeleting(false);
      setConfirmDelete(null);
    }
  };

  const totals = data?.totals ?? {
    repo_count: 0,
    tree_count: 0,
    file_count: 0,
    chunk_total: 0,
    pending_files: 0,
  };

  return (
    <div className="space-y-5">
      <div className="flex flex-col sm:flex-row justify-between items-start sm:items-center gap-3">
        <div>
          <h2 className="text-sm font-semibold text-ink">Code Index &amp; AST Graph</h2>
          <p className="text-xs text-muted mt-0.5 max-w-2xl leading-relaxed">
            Deterministic Tree-sitter AST chunks, <code className="font-mono text-ink-2">:CALLS</code> &amp;{" "}
            <code className="font-mono text-ink-2">:IMPORTS_FILE</code> edges synced by{" "}
            <code className="font-mono text-ink-2">kode</code> CLI or indexed directly from a local folder
            (zero LLM tokens). Secret files (<code className="font-mono">.env</code>, keys, credentials) are excluded.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2 shrink-0">
          <input
            ref={folderInputRef}
            type="file"
            multiple
            className="hidden"
            onChange={(e) => void handleFolderPicked(e)}
          />
          <button
            type="button"
            disabled={indexingProgress !== null}
            onClick={() => folderInputRef.current?.click()}
            className="btn-accent flex items-center gap-1.5 px-3 py-1.5 text-xs cursor-pointer disabled:opacity-50"
            title={`Index a local source folder into project "${repoLabel(activeProjectId)}"`}
          >
            {indexingProgress ? (
              <Loader2 className="w-3.5 h-3.5 animate-spin motion-reduce:animate-none" />
            ) : (
              <FolderUp className="w-3.5 h-3.5" />
            )}
            <span>{indexingProgress ?? "Index local folder"}</span>
          </button>
          <button
            type="button"
            onClick={onOpenConnect}
            className="btn-second px-3 py-1.5 text-xs cursor-pointer"
          >
            Setup kode
          </button>
          <button
            type="button"
            onClick={() => {
              setLoading(true);
              void loadRepos();
            }}
            disabled={loading}
            className="btn-second flex items-center gap-1.5 px-3 py-1.5 text-xs cursor-pointer disabled:opacity-50"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${loading ? "animate-spin motion-reduce:animate-none" : ""}`} />
            <span>Refresh</span>
          </button>
        </div>
      </div>

      {/* Exact counted summary strip */}
      <section
        aria-label="Code index metrics"
        className="bg-panel border border-line rounded-xl grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-5 divide-y sm:divide-y-0 sm:divide-x divide-line overflow-hidden"
      >
        {[
          { label: "Repositories", value: totals.repo_count.toLocaleString(), tone: "text-ink" },
          { label: "Checkouts", value: totals.tree_count.toLocaleString(), tone: "text-ink" },
          { label: "Indexed files", value: totals.file_count.toLocaleString(), tone: "text-ink" },
          { label: "AST chunks", value: totals.chunk_total.toLocaleString(), tone: "text-ink" },
          {
            label: "Pending embeddings",
            value: totals.pending_files.toLocaleString(),
            tone: totals.pending_files > 0 ? "text-amber-400" : "text-emerald-400",
          },
        ].map((item) => (
          <div key={item.label} className="px-4 py-3 flex flex-col gap-1 min-w-0">
            <div className="flex items-center justify-between gap-2 text-[11px]">
              <span className="text-muted truncate">{item.label}</span>
              <span className="text-emerald-400/90 shrink-0">counted</span>
            </div>
            <span className={`text-lg font-semibold tabular-nums leading-tight ${item.tone}`}>
              {item.value}
            </span>
          </div>
        ))}
      </section>

      {error && (
        <div
          role="alert"
          className="flex items-start gap-2 text-xs bg-red-500/10 border border-red-500/25 text-red-400 rounded-lg px-3.5 py-2.5"
        >
          <AlertCircle className="w-4 h-4 shrink-0 mt-px" />
          <span>{error}</span>
        </div>
      )}

      {loading && !data ? (
        <div className="bg-panel border border-line rounded-xl py-16 flex items-center justify-center gap-2 text-xs text-muted">
          <Loader2 className="w-4 h-4 animate-spin motion-reduce:animate-none text-ink" />
          Loading synced repositories…
        </div>
      ) : !data || data.repos.length === 0 ? (
        <div className="bg-panel border border-line rounded-xl px-6 py-14 text-center space-y-3">
          <FileCode2 className="w-6 h-6 text-faint mx-auto" aria-hidden="true" />
          <div className="space-y-1 max-w-md mx-auto">
            <h3 className="text-sm font-medium text-ink">
              No code synced for{" "}
              {activeProjectId ? `"${repoLabel(activeProjectId)}"` : "this server"} yet
            </h3>
            <p className="text-xs text-muted leading-relaxed">
              Enable <code className="font-mono text-ink-2">remote.mode: sync</code> in{" "}
              <code className="font-mono text-ink-2">~/.kode/config.yaml</code> and run{" "}
              <code className="font-mono text-ink-2">semantic_search</code> in any repository.
              Each local checkout syncs incrementally under its own tree ID.
            </p>
          </div>
          <div className="pt-1 flex items-center justify-center gap-2">
            <button
              type="button"
              disabled={indexingProgress !== null}
              onClick={() => folderInputRef.current?.click()}
              className="btn-accent px-4 py-1.5 text-xs cursor-pointer disabled:opacity-50"
            >
              {indexingProgress ?? "Index local folder"}
            </button>
            <button
              type="button"
              onClick={onOpenConnect}
              className="btn-second px-4 py-1.5 text-xs cursor-pointer"
            >
              View kode setup
            </button>
          </div>
        </div>
      ) : (
        <div
          className={`grid grid-cols-1 ${
            sidebarCollapsed ? "" : "lg:grid-cols-[260px_minmax(0,1fr)]"
          } gap-5 items-start`}
        >
          {/* Left pane: repositories grouped with their per-checkout trees */}
          {!sidebarCollapsed && (
            <aside className="bg-panel border border-line rounded-xl overflow-hidden">
            <div className="px-4 py-3 border-b border-line bg-panel-2/40 flex items-center justify-between">
              <span className="text-xs font-medium text-muted">Synced checkouts</span>
              <span className="text-[11px] text-muted tabular-nums">
                {data.totals.tree_count} total
              </span>
            </div>

            <div className="divide-y divide-line">
              {data.repos.map((repo) => {
                const isCurrentProject = repo.repo_key === activeProjectId;
                const friendlyName = repoLabel(repo.repo_key);
                const showRawKey = friendlyName !== repo.repo_key;
                return (
                  <div key={repo.repo_key} className="p-3 space-y-2">
                    <div className="flex items-start justify-between gap-2 px-1">
                      <div className="min-w-0">
                        <div className="flex items-center gap-1.5">
                          <FolderGit2 className="w-3.5 h-3.5 text-muted shrink-0" aria-hidden="true" />
                          <span className="text-xs font-semibold text-ink truncate" title={repo.repo_key}>
                            {friendlyName}
                          </span>
                        </div>
                        {showRawKey && (
                          <p className="text-[10px] font-mono text-muted truncate mt-0.5 pl-5">
                            {repo.repo_key}
                          </p>
                        )}
                        {isCurrentProject && (
                          <span className="inline-block ml-5 mt-1 text-[10px] font-medium text-ink-2 bg-panel-3 border border-line-strong rounded px-1.5 py-0.5">
                            Current project
                          </span>
                        )}
                      </div>
                      <button
                        type="button"
                        onClick={() =>
                          setConfirmDelete({
                            kind: "repo",
                            repoKey: repo.repo_key,
                            label: friendlyName,
                          })
                        }
                        aria-label={`Delete all checkouts for ${friendlyName}`}
                        title="Delete all checkouts for this repository"
                        className="p-1 text-muted hover:text-red-400 hover:bg-red-500/10 rounded transition-colors cursor-pointer shrink-0"
                      >
                        <Trash2 className="w-3.5 h-3.5" />
                      </button>
                    </div>

                    <ul className="space-y-1">
                      {repo.trees.map((tree) => {
                        const isSelected =
                          selected?.repoKey === repo.repo_key && selected?.treeId === tree.tree_id;
                        return (
                          <li key={tree.tree_id} className="flex items-center gap-1">
                            <button
                              type="button"
                              onClick={() => handleSelectTree(repo.repo_key, tree.tree_id)}
                              aria-current={isSelected ? "true" : undefined}
                              className={`flex-1 min-w-0 text-left px-2.5 py-2 rounded-lg border transition-colors cursor-pointer ${
                                isSelected
                                  ? "bg-panel-3 border-line-strong text-ink"
                                  : "bg-transparent border-transparent hover:bg-panel-2 text-ink-2"
                              }`}
                            >
                              <div className="flex items-center justify-between gap-2">
                                <span className="inline-flex items-center gap-1.5 text-xs font-mono">
                                  <GitBranch className="w-3 h-3 text-muted shrink-0" aria-hidden="true" />
                                  {tree.tree_id.slice(0, 8)}
                                </span>
                                <span className="text-[11px] text-muted tabular-nums">
                                  {tree.file_count} files
                                </span>
                              </div>
                              <div className="flex items-center justify-between gap-2 mt-1 text-[10px] text-muted">
                                <span className="tabular-nums">{tree.chunk_total} chunks</span>
                                {tree.pending_files > 0 ? (
                                  <span className="text-amber-400 tabular-nums">
                                    {tree.pending_files} pending
                                  </span>
                                ) : (
                                  <span className="text-emerald-400/90">embedded</span>
                                )}
                              </div>
                            </button>
                            <button
                              type="button"
                              onClick={() =>
                                setConfirmDelete({
                                  kind: "tree",
                                  repoKey: repo.repo_key,
                                  treeId: tree.tree_id,
                                  label: `${friendlyName} (${tree.tree_id.slice(0, 8)})`,
                                })
                              }
                              aria-label={`Delete checkout ${tree.tree_id.slice(0, 8)}`}
                              title="Delete this checkout's index"
                              className="p-1.5 text-muted hover:text-red-400 hover:bg-red-500/10 rounded-md transition-colors cursor-pointer shrink-0"
                            >
                              <Trash2 className="w-3.5 h-3.5" />
                            </button>
                          </li>
                        );
                      })}
                    </ul>
                  </div>
                );
              })}
            </div>
          </aside>
          )}

          {/* Right pane: checkout details + Search / Files */}
          <div className="bg-panel border border-line rounded-xl overflow-hidden min-w-0">
            {selectedTree ? (
              <>
                <div className="px-5 py-4 border-b border-line space-y-3">
                  <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2">
                    <div className="min-w-0">
                      <h3 className="text-sm font-semibold text-ink truncate">
                        {repoLabel(selectedTree.repo_key)}{" "}
                        <span className="font-mono text-xs font-normal text-muted">
                          / {selectedTree.tree_id.slice(0, 8)}
                        </span>
                      </h3>
                      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-muted mt-1">
                        <span className="tabular-nums">
                          {selectedTree.file_count.toLocaleString()} files ·{" "}
                          {selectedTree.chunk_total.toLocaleString()} chunks
                        </span>
                        {selectedTree.root_hash && (
                          <button
                            type="button"
                            onClick={() => handleCopy("root-hash", selectedTree.root_hash)}
                            className="inline-flex items-center gap-1 font-mono hover:text-ink transition-colors cursor-pointer"
                            title={`Root hash: ${selectedTree.root_hash} (click to copy)`}
                          >
                            <span>root {selectedTree.root_hash.slice(0, 12)}</span>
                            {copiedKey === "root-hash" ? (
                              <Check className="w-3 h-3 text-emerald-400" />
                            ) : (
                              <Copy className="w-3 h-3" />
                            )}
                          </button>
                        )}
                        <span>
                          {selectedTree.embedding_model
                            ? `${selectedTree.embedding_model} (${selectedTree.embedding_dim}d)`
                            : "Full-text only (no embedder)"}
                        </span>
                        <span>Synced {formatWhen(selectedTree.updated_at)}</span>
                      </div>
                    </div>

                    <div className="flex items-center gap-2 shrink-0 flex-wrap">
                      <button
                        type="button"
                        onClick={() => setSidebarCollapsed((v) => !v)}
                        title={sidebarCollapsed ? "Show checkouts sidebar" : "Hide checkouts sidebar"}
                        aria-label={sidebarCollapsed ? "Show checkouts sidebar" : "Hide checkouts sidebar"}
                        className="hidden lg:inline-flex items-center gap-1.5 h-8 px-2.5 rounded-lg bg-panel-2 border border-line text-[11px] font-medium text-muted hover:text-ink transition-colors cursor-pointer"
                      >
                        {sidebarCollapsed ? (
                          <PanelLeftOpen className="w-3.5 h-3.5" />
                        ) : (
                          <PanelLeftClose className="w-3.5 h-3.5" />
                        )}
                        <span>{sidebarCollapsed ? "Checkouts" : "Wide view"}</span>
                      </button>

                      <div className="flex bg-panel-2 border border-line rounded-lg p-0.5 shrink-0 w-fit">
                      {(
                        [
                          ["search", "Search code"],
                          ["graph", "Code graph"],
                          ["files", `Indexed files (${selectedTree.file_count})`],
                        ] as const
                      ).map(([tabKey, label]) => (
                        <button
                          key={tabKey}
                          type="button"
                          onClick={() => setDetailTab(tabKey)}
                          className={`px-3 py-1 rounded-md text-xs font-medium transition-colors cursor-pointer ${
                            detailTab === tabKey
                              ? "bg-ink text-canvas"
                              : "text-muted hover:text-ink"
                          }`}
                        >
                          {label}
                        </button>
                      ))}
                      </div>
                    </div>
                  </div>
                </div>

                {detailTab === "search" ? (
                  <div className="p-5 space-y-4">
                    <form onSubmit={handleSearch} className="grid grid-cols-1 sm:grid-cols-[minmax(0,1fr)_200px_auto] gap-2">
                      <div className="relative">
                        <Search
                          aria-hidden="true"
                          className="absolute left-2.5 top-1/2 -translate-y-1/2 w-3.5 h-3.5 text-muted pointer-events-none"
                        />
                        <input
                          type="search"
                          aria-label="Search indexed code"
                          value={query}
                          onChange={(e) => setQuery(e.target.value)}
                          placeholder="Search functions, types, or concepts…"
                          className="w-full h-8 bg-panel-2 border border-line rounded-lg pl-8 pr-3 text-xs text-ink focus:border-line-strong transition-colors"
                        />
                      </div>
                      <input
                        type="text"
                        aria-label="Filter by path prefix"
                        value={pathPrefix}
                        onChange={(e) => setPathPrefix(e.target.value)}
                        placeholder="Path prefix (optional)"
                        className="h-8 bg-panel-2 border border-line rounded-lg px-3 text-xs font-mono text-ink focus:border-line-strong transition-colors"
                      />
                      <button
                        type="submit"
                        disabled={searching || !query.trim()}
                        className="btn-accent h-8 px-4 text-xs flex items-center justify-center gap-1.5 cursor-pointer disabled:opacity-40"
                      >
                        {searching ? (
                          <Loader2 className="w-3.5 h-3.5 animate-spin motion-reduce:animate-none" />
                        ) : (
                          <Search className="w-3.5 h-3.5" />
                        )}
                        <span>Search</span>
                      </button>
                    </form>

                    {searchError && (
                      <div
                        role="alert"
                        className="flex items-start gap-2 text-xs bg-red-500/10 border border-red-500/25 text-red-400 rounded-lg px-3 py-2"
                      >
                        <AlertCircle className="w-4 h-4 shrink-0 mt-px" />
                        <span>{searchError}</span>
                      </div>
                    )}

                    {hits === null ? (
                      <div className="py-12 text-center text-xs text-muted">
                        Run a hybrid full-text + vector query against this checkout&apos;s indexed chunks.
                      </div>
                    ) : hits.length === 0 ? (
                      <div className="py-12 text-center text-xs text-muted">
                        No matching code chunks found.
                      </div>
                    ) : (
                      <div className="space-y-3">
                        {hits.map((hit, idx) => {
                          const hitKey = `${hit.rel_path}:${hit.start_line}:${idx}`;
                          return (
                            <article
                              key={hitKey}
                              className="bg-panel-2/60 border border-line rounded-lg overflow-hidden"
                            >
                              <div className="px-3.5 py-2 border-b border-line flex items-center justify-between gap-2 flex-wrap">
                                <div className="flex items-center gap-2 min-w-0">
                                  <span className="font-mono text-xs font-medium text-ink truncate">
                                    {hit.rel_path}:{hit.start_line}-{hit.end_line}
                                  </span>
                                  {hit.symbol_name && (
                                    <span className="px-1.5 py-0.5 rounded bg-panel-3 border border-line-strong font-mono text-[11px] text-ink-2 shrink-0">
                                      {hit.symbol_kind ? `${hit.symbol_kind} ` : ""}
                                      {hit.symbol_name}
                                    </span>
                                  )}
                                </div>
                                <div className="flex items-center gap-2 shrink-0 text-[11px] text-muted">
                                  <span className="font-mono">
                                    {hit.channels.join(" + ")} · {hit.score.toFixed(4)}
                                  </span>
                                  <button
                                    type="button"
                                    onClick={() => handleCopy(hitKey, hit.content)}
                                    aria-label={`Copy snippet from ${hit.rel_path}`}
                                    className="p-1 hover:bg-panel-3 rounded text-muted hover:text-ink transition-colors cursor-pointer"
                                    title="Copy snippet"
                                  >
                                    {copiedKey === hitKey ? (
                                      <Check className="w-3.5 h-3.5 text-emerald-400" />
                                    ) : (
                                      <Copy className="w-3.5 h-3.5" />
                                    )}
                                  </button>
                                </div>
                              </div>
                              <HighlightedSnippet
                                content={hit.content}
                                pathOrLang={hit.rel_path}
                                startLine={hit.start_line}
                              />
                            </article>
                          );
                        })}
                      </div>
                    )}
                  </div>
                ) : detailTab === "graph" ? (
                  <CodeGraphPanel
                    key={`${selectedTree.repo_key}/${selectedTree.tree_id}`}
                    token={token}
                    repoKey={selectedTree.repo_key}
                    treeId={selectedTree.tree_id}
                  />
                ) : (
                  <div>
                    <div className="px-5 py-3 border-b border-line flex flex-col sm:flex-row items-start sm:items-center justify-between gap-2 bg-panel-2/30">
                      <div className="relative w-full sm:w-72">
                        <Search
                          aria-hidden="true"
                          className="absolute left-2.5 top-1/2 -translate-y-1/2 w-3.5 h-3.5 text-muted pointer-events-none"
                        />
                        <input
                          type="search"
                          aria-label="Filter indexed files by path or language"
                          value={fileFilter}
                          onChange={(e) => setFileFilter(e.target.value)}
                          placeholder="Filter by path or language…"
                          className="w-full h-8 bg-panel-2 border border-line rounded-lg pl-8 pr-3 text-xs text-ink focus:border-line-strong transition-colors"
                        />
                      </div>
                      {filesData && (
                        <span className="text-[11px] text-muted tabular-nums">
                          Showing {filesData.files.length} of {filesData.total} file
                          {filesData.total === 1 ? "" : "s"}
                        </span>
                      )}
                    </div>

                    {filesError && (
                      <div role="alert" className="m-4 text-xs text-red-400 bg-red-500/10 border border-red-500/25 rounded-lg px-3 py-2">
                        {filesError}
                      </div>
                    )}

                    {loadingFiles && !filesData ? (
                      <div className="py-12 flex items-center justify-center gap-2 text-xs text-muted">
                        <Loader2 className="w-4 h-4 animate-spin motion-reduce:animate-none text-ink" />
                        Loading file manifest…
                      </div>
                    ) : filesData && filesData.files.length > 0 ? (
                      <div className="overflow-x-auto">
                        <table className="w-full text-left border-collapse text-xs">
                          <thead>
                            <tr className="border-b border-line text-muted bg-panel-2/40">
                              <th className="py-2.5 pl-5 pr-4 font-medium">Path</th>
                              <th className="py-2.5 pr-4 font-medium">Language</th>
                              <th className="py-2.5 pr-4 font-medium">Chunks</th>
                              <th className="py-2.5 pr-4 font-medium">Vectors</th>
                              <th className="py-2.5 pr-4 font-medium">SHA-256</th>
                              <th className="py-2.5 pr-5 text-right font-medium">Updated</th>
                            </tr>
                          </thead>
                          <tbody className="divide-y divide-line">
                            {filesData.files.map((f) => (
                              <tr key={f.rel_path} className="hover:bg-panel-2/60 transition-colors">
                                <td className="py-2.5 pl-5 pr-4 font-mono text-ink truncate max-w-md" title={f.rel_path}>
                                  {f.rel_path}
                                </td>
                                <td className="py-2.5 pr-4 text-muted">{f.language || "—"}</td>
                                <td className="py-2.5 pr-4 text-muted tabular-nums">{f.chunk_count}</td>
                                <td className="py-2.5 pr-4">
                                  {f.embedded ? (
                                    <span className="text-emerald-400">Embedded</span>
                                  ) : (
                                    <span className="text-amber-400">Pending</span>
                                  )}
                                </td>
                                <td className="py-2.5 pr-4 font-mono text-muted" title={f.sha256}>
                                  {f.sha256.slice(0, 8)}
                                </td>
                                <td className="py-2.5 pr-5 text-right text-muted whitespace-nowrap">
                                  {formatWhen(f.updated_at)}
                                </td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    ) : (
                      <div className="py-12 text-center text-xs text-muted">
                        No indexed files match this filter.
                      </div>
                    )}
                  </div>
                )}
              </>
            ) : (
              <div className="py-16 text-center text-xs text-muted">
                Select a checkout on the left to search or inspect indexed files.
              </div>
            )}
          </div>
        </div>
      )}

      <ConfirmDialog
        open={confirmDelete !== null}
        onClose={() => setConfirmDelete(null)}
        onConfirm={() => void handleConfirmDelete()}
        title={
          confirmDelete?.kind === "repo"
            ? "Delete repository code index?"
            : "Delete checkout code index?"
        }
        message={
          confirmDelete?.kind === "repo"
            ? `Remove every synced checkout, file manifest, and Neo4j code chunk for "${confirmDelete.label}". Memory facts and documents are untouched; kode can rebuild the index on the next sync.`
            : `Remove the file manifest and Neo4j code chunks for checkout "${confirmDelete?.label}". Memory facts are untouched; kode can rebuild this checkout on the next sync.`
        }
        confirmLabel="Delete index"
        loading={deleting}
        variant="danger"
      />
    </div>
  );
}
