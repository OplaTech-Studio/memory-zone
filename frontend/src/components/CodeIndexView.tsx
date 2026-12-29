"use client";

import {
  Activity,
  useEffect,
  useRef,
  useState,
  useSyncExternalStore,
  type ChangeEvent,
  type FormEvent,
} from "react";
import { Check, Copy, FolderUp, Loader2, Trash2 } from "lucide-react";

import {
  cleanPathPrefix,
  deriveFolderTreeId,
  normalizePickedCodePath,
  shouldIndexSourcePath,
} from "@/lib/codeFolderFilter";
import { formatDate, parseDate } from "@/lib/formatDate";
import type { Project } from "@/types";
import CodeGraphPanel, { CodeSnippet, ErrorNote, codeRequest } from "./CodeGraphPanel";
import ConfirmDialog from "./ConfirmDialog";

interface CodeTree {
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

interface CodeFiles {
  total: number;
  files: {
    rel_path: string;
    sha256: string;
    language: string;
    chunk_count: number;
    embedded: boolean;
    embedding_model: string;
    updated_at: string | null;
  }[];
}

interface CodeSearchHit {
  rel_path: string;
  symbol_name: string;
  symbol_kind: string;
  start_line: number;
  end_line: number;
  content: string;
  channels: string[];
}

interface CodeIndexViewProps {
  token: string | null;
  projects: Project[];
  activeProjectId: string;
  onOpenConnect: () => void;
  showNotice: (msg: string) => void;
  /** Any change of this value loads the page again, for a refresh button outside of it. */
  refreshKey: number;
}

interface Indexing {
  projectId: string;
  /** "Indexed 60 of 90 files"; not there when it is over. */
  progress?: string;
  /** Why it did not finish. */
  problem?: string;
}

// Outside the component, as the upload of documents: indexing goes on while someone looks at another
// page of the dashboard, and how it went has to be there when they come back.
let current: Indexing | null = null;
const listeners = new Set<() => void>();

function setIndexing(next: Indexing | null) {
  current = next;
  listeners.forEach((listener) => listener());
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

const AGO = new Intl.RelativeTimeFormat("en", { numeric: "auto" });

function formatAgo(iso: string | null): string {
  if (!iso) return "at an unknown time";
  const minutes = Math.round((parseDate(iso).getTime() - Date.now()) / 60_000);
  if (minutes >= 0) return "just now";
  if (minutes > -60) return AGO.format(minutes, "minute");
  if (minutes > -24 * 60) return AGO.format(Math.round(minutes / 60), "hour");
  return AGO.format(Math.round(minutes / (24 * 60)), "day");
}

const countFiles = (n: number) => `${n.toLocaleString("en")} ${n === 1 ? "file" : "files"}`;

const INPUT =
  "h-8 w-full bg-panel-2 border border-line rounded-lg px-3 text-xs text-ink focus:border-line-strong transition-colors";

function CopyButton({
  text,
  label,
  showNotice,
}: {
  text: string;
  label: string;
  showNotice: (msg: string) => void;
}) {
  const [copied, setCopied] = useState(false);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch {
      // Browsers offer the clipboard on https and localhost only.
      showNotice("Could not copy. Select the text and copy it with the keyboard.");
    }
  };
  return (
    <button
      type="button"
      onClick={() => void copy()}
      aria-label={copied ? "Copied" : label}
      title={label}
      className="p-1.5 hover:bg-panel-3 rounded text-muted hover:text-ink transition-colors cursor-pointer shrink-0"
    >
      {copied ? <Check className="w-3.5 h-3.5 text-emerald-400" /> : <Copy className="w-3.5 h-3.5" />}
    </button>
  );
}

interface TreeProps {
  token: string | null;
  tree: CodeTree;
}

const EXAMPLES = ["where are errors handled", "how does the program start", "read the configuration"];

function CodeSearch({ token, tree, showNotice }: TreeProps & { showNotice: (msg: string) => void }) {
  const [query, setQuery] = useState("");
  const [folder, setFolder] = useState("");
  const [searching, setSearching] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<{ query: string; hits: CodeSearchHit[] } | null>(null);

  const search = async (text: string) => {
    setQuery(text);
    setSearching(true);
    setError(null);
    try {
      const { hits } = await codeRequest<{ hits: CodeSearchHit[] }>(
        token,
        "/code/search",
        "search the code",
        {
          body: {
            repo_key: tree.repo_key,
            tree_id: tree.tree_id,
            query: text,
            path_prefix: cleanPathPrefix(folder),
            limit: 12,
          },
        },
      );
      setResult({ query: text, hits });
    } catch (err) {
      setResult(null); // or what was found before would stand under this question
      setError((err as Error).message);
    }
    setSearching(false);
  };

  return (
    <div className="p-4 sm:p-5 space-y-4">
      <form
        onSubmit={(e: FormEvent) => {
          e.preventDefault();
          if (query.trim()) void search(query.trim());
        }}
        className="grid grid-cols-1 sm:grid-cols-[minmax(0,1fr)_200px_auto] gap-2"
      >
        <input
          type="search"
          aria-label="Search this code"
          maxLength={4096}
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder="What the code does, or a name in it"
          className={INPUT}
        />
        <input
          type="search"
          aria-label="Search only in this folder"
          maxLength={1024}
          value={folder}
          onChange={(e) => setFolder(e.target.value)}
          placeholder="Folder (optional)"
          className={INPUT}
        />
        <button
          type="submit"
          disabled={searching || !query.trim()}
          className="btn-accent h-8 px-4 text-xs flex items-center justify-center gap-1.5 cursor-pointer disabled:opacity-40"
        >
          {searching && <Loader2 className="w-3.5 h-3.5 animate-spin motion-reduce:animate-none" />}
          Search
        </button>
      </form>

      {error && <ErrorNote>{error}</ErrorNote>}

      {result ? (
        <>
          <p role="status" className="text-xs text-muted">
            {result.hits.length > 0
              ? `Best matches for "${result.query}"`
              : `Nothing found for "${result.query}". Try other words${folder.trim() ? ", or search all folders" : ""}.`}
          </p>
          {result.hits.map((hit) => (
            <article
              key={`${hit.rel_path}:${hit.start_line}`}
              className="bg-panel-2/60 border border-line rounded-lg overflow-hidden"
            >
              <div className="pl-3.5 pr-2 py-1.5 border-b border-line flex items-center justify-between gap-2">
                <h3
                  className="min-w-0 font-mono text-xs font-medium text-ink wrap-anywhere"
                  title={`Found by ${hit.channels.map((c) => (c === "vector" ? "meaning" : "words")).join(" and ")}`}
                >
                  {hit.rel_path}<span className="whitespace-nowrap">:{hit.start_line}-{hit.end_line}</span>{" "}
                  <span className="font-normal text-muted">
                    {hit.symbol_kind} {hit.symbol_name}
                  </span>
                </h3>
                <CopyButton text={hit.content} label="Copy this code" showNotice={showNotice} />
              </div>
              <CodeSnippet content={hit.content} path={hit.rel_path} startLine={hit.start_line} />
            </article>
          ))}
        </>
      ) : (
        <div className="py-8 text-center text-xs text-muted space-y-3">
          <p>Ask in your own words, or search for a name. For example:</p>
          <div className="flex flex-wrap justify-center gap-2">
            {EXAMPLES.map((example) => (
              <button
                key={example}
                type="button"
                disabled={searching}
                onClick={() => void search(example)}
                className="btn-second px-3 py-1.5 text-xs cursor-pointer disabled:opacity-50"
              >
                {example}
              </button>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}

function FileList({ token, tree }: TreeProps) {
  const [filter, setFilter] = useState("");
  const [page, setPage] = useState<CodeFiles | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    const timer = window.setTimeout(async () => {
      try {
        const params = new URLSearchParams({ limit: "500", q: filter.trim() });
        const next = await codeRequest<CodeFiles>(
          token,
          `/code/${encodeURIComponent(tree.repo_key)}/${tree.tree_id}/files?${params}`,
          "load the files",
          { signal: controller.signal },
        );
        if (controller.signal.aborted) return;
        setPage(next);
        setError(null);
      } catch (err) {
        if (!controller.signal.aborted) setError((err as Error).message);
      }
    }, 150);
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [token, tree, filter]);

  return (
    <div>
      <div className="px-4 sm:px-5 py-3 border-b border-line flex flex-wrap items-center justify-between gap-2">
        <input
          type="search"
          aria-label="Filter files by path or language"
          maxLength={256}
          value={filter}
          onChange={(e) => setFilter(e.target.value)}
          placeholder="Path or language"
          className={`${INPUT} sm:w-72`}
        />
        {page && page.files.length < page.total && (
          <p className="text-[0.6875rem] text-muted">
            The first {page.files.length} of {countFiles(page.total)}. Filter to see others.
          </p>
        )}
      </div>

      {error ? (
        <div className="p-4 sm:p-5">
          <ErrorNote>{error}</ErrorNote>
        </div>
      ) : !page || page.files.length === 0 ? (
        <p role="status" className="py-12 text-center text-xs text-muted">
          {page ? `No file here matches "${filter.trim()}".` : "Loading the files…"}
        </p>
      ) : (
        <table className="w-full text-left text-xs">
          <thead>
            <tr className="border-b border-line text-muted">
              <th className="py-2.5 pl-4 sm:pl-5 pr-4 font-medium">File</th>
              <th className="py-2.5 pr-4 font-medium hidden sm:table-cell">Language</th>
              <th className="py-2.5 pr-4 sm:pr-5 text-right font-medium">Updated</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-line">
            {page.files.map((f) => (
              <tr key={f.rel_path} className="hover:bg-panel-2/60 transition-colors">
                <td
                  className="py-2.5 pl-4 sm:pl-5 pr-4 font-mono text-ink wrap-anywhere"
                  title={`SHA-256 ${f.sha256}, in ${f.chunk_count} searchable parts`}
                >
                  {f.rel_path}{" "}
                  {f.chunk_count === 0 ? (
                    <span className="font-sans text-muted">nothing in it to search</span>
                  ) : (
                    tree.embedding_model &&
                    !(f.embedded && f.embedding_model === tree.embedding_model) && (
                      <span className="font-sans text-amber-400">not yet found by meaning</span>
                    )
                  )}
                </td>
                <td className="py-2.5 pr-4 text-muted hidden sm:table-cell">{f.language}</td>
                <td className="py-2.5 pr-4 sm:pr-5 text-right text-muted whitespace-nowrap">
                  {formatDate(f.updated_at)}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}

export default function CodeIndexView({
  token,
  projects,
  activeProjectId,
  onOpenConnect,
  showNotice,
  refreshKey,
}: CodeIndexViewProps) {
  const [loaded, setLoaded] = useState<{ project: string; trees: CodeTree[] } | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [reloads, setReloads] = useState(0);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [tab, setTab] = useState<"search" | "graph" | "files">("search");
  const indexing = useSyncExternalStore(subscribe, () => current, () => null);
  const busy = indexing?.progress !== undefined;
  const [toDelete, setToDelete] = useState<CodeTree[]>([]);
  const [deleting, setDeleting] = useState(false);
  const folderInputRef = useRef<HTMLInputElement | null>(null);

  // Never the checkouts of the project shown before.
  const trees = loaded?.project === activeProjectId ? loaded.trees : null;
  const tree = trees?.find((t) => t.tree_id === selectedId) ?? trees?.[0];
  const siblings = trees?.filter((t) => t.repo_key === tree?.repo_key) ?? [];
  const nameOf = (repoKey: string) => projects.find((p) => p.id === repoKey)?.name ?? repoKey;

  useEffect(() => {
    const controller = new AbortController();
    void (async () => {
      try {
        const { repos } = await codeRequest<{ repos: { trees: CodeTree[] }[] }>(
          token,
          `/code/repos?repo_key=${encodeURIComponent(activeProjectId)}`,
          "load the code of this project",
          { signal: controller.signal },
        );
        if (controller.signal.aborted) return;
        setLoaded({ project: activeProjectId, trees: repos.flatMap((r) => r.trees) });
        setLoadError(null);
      } catch (err) {
        if (controller.signal.aborted) return;
        setLoadError((err as Error).message);
      }
    })();
    return () => controller.abort();
  }, [token, activeProjectId, reloads, refreshKey, busy]); // busy: once more when the indexing is over

  // Goes through the effect, because the project may have changed since.
  const reload = () => setReloads((n) => n + 1);

  const handleFolderPicked = async (e: ChangeEvent<HTMLInputElement>) => {
    const picked = Array.from(e.target.files ?? []);
    e.target.value = "";
    if (picked.length === 0) return;

    const repoKey = activeProjectId || "default";
    const folderName = picked[0].webkitRelativePath.split("/")[0] || "folder";
    const treeId = deriveFolderTreeId(repoKey, folderName);
    const eligible = picked
      .map((file) => ({ file, path: normalizePickedCodePath(file.webkitRelativePath, file.name) }))
      .filter(({ file, path }) => shouldIndexSourcePath(path, file.size));

    setActionError(null);
    if (eligible.length === 0) {
      setActionError(
        `Nothing in "${folderName}" can be indexed. Choose a folder with Go, TypeScript, JavaScript, Python, Rust, shell, SQL, Markdown, YAML, TOML or JSON files of at most 512 KiB each.`,
      );
      return;
    }

    const batches: (typeof eligible)[] = [];
    let bytes = Infinity;
    for (const item of eligible) {
      bytes += item.file.size;
      if (bytes > 3_500_000 || batches.at(-1)!.length >= 60) {
        batches.push([]);
        bytes = item.file.size;
      }
      batches.at(-1)!.push(item);
    }

    const what = `index "${folderName}"`;
    let sent = 0;
    let refused = 0;
    const say = (progress: string) => setIndexing({ projectId: activeProjectId, progress });
    const askBeforeClosing = (e: BeforeUnloadEvent) => e.preventDefault();
    window.addEventListener("beforeunload", askBeforeClosing);
    say(`Indexing ${countFiles(eligible.length)}`);
    let problem: string | undefined;
    try {
      // Files that are gone from the folder since it was last indexed go with the last batch.
      const kept = new Set(eligible.map((x) => x.path));
      const known = await codeRequest<CodeFiles>(
        token,
        `/code/${encodeURIComponent(repoKey)}/${treeId}/files?limit=2000`,
        what,
      );
      const gone = known.files.map((f) => f.rel_path).filter((p) => !kept.has(p));

      for (const batch of batches) {
        const isLast = batch === batches.at(-1);
        const files = await Promise.all(
          batch.map(async ({ file, path }) => {
            const content = await file.text().catch(() => {
              throw new Error(`Could not read ${path}. It may have changed since you chose the folder. Choose it again.`);
            });
            return { rel_path: path, content };
          }),
        );
        const { rejected_paths } = await codeRequest<{ rejected_paths: unknown[] }>(
          token,
          "/code/index-files",
          what,
          {
            body: {
              repo_key: repoKey,
              tree_id: treeId,
              files,
              deleted_paths: isLast ? gone : [],
              replace_all: batches.length === 1,
            },
          },
        );
        sent += batch.length;
        refused += rejected_paths.length;
        say(`Indexed ${sent} of ${countFiles(eligible.length)}`);
      }

      setSelectedId(treeId);
      setTab("graph");
      const leftOut = picked.length - eligible.length + refused;
      showNotice(
        `Indexed ${countFiles(sent - refused)} of "${folderName}". Index it again after you change it.` +
          (leftOut > 0 ? ` Left out ${leftOut}: other types, dependencies, secrets or too large.` : ""),
      );
    } catch (err) {
      problem =
        (err as Error).message +
        (sent > 0 ? ` ${sent} of ${countFiles(eligible.length)} are saved. Index the folder again for the rest.` : "");
    }
    window.removeEventListener("beforeunload", askBeforeClosing);
    setIndexing(problem ? { projectId: activeProjectId, problem } : null);
  };

  const handleDelete = async () => {
    const [{ repo_key, tree_id }] = toDelete;
    setDeleting(true);
    setActionError(null);
    try {
      const { deleted_files } = await codeRequest<{ deleted_files: number }>(
        token,
        `/code/${encodeURIComponent(repo_key)}${toDelete.length > 1 ? "" : `/${tree_id}`}`,
        toDelete.length > 1 ? "delete the checkouts" : "delete the checkout",
        { method: "DELETE" },
      );
      showNotice(`Deleted ${countFiles(deleted_files)} from the index.`);
      reload();
    } catch (err) {
      setActionError((err as Error).message);
    }
    setDeleting(false);
    setToDelete([]);
  };

  const pickFolder = () => folderInputRef.current?.click();
  const quiet =
    "flex items-center gap-1.5 text-muted hover:text-ink transition-colors cursor-pointer disabled:opacity-50";

  return (
    <div className="space-y-4">
      {/* React does not know webkitdirectory as a prop; it is what makes the input take a folder. */}
      <input
        ref={folderInputRef}
        type="file"
        multiple
        className="hidden"
        aria-label="Folder to index"
        onChange={(e) => void handleFolderPicked(e)}
        {...{ webkitdirectory: "" }}
      />

      {busy && (
        <p
          role="status"
          className="flex items-center gap-2 text-xs text-ink-2 bg-panel border border-line rounded-lg px-3 py-2"
        >
          <Loader2 className="w-4 h-4 shrink-0 animate-spin motion-reduce:animate-none" aria-hidden="true" />
          {indexing.progress}
          {indexing.projectId !== activeProjectId && ` for ${nameOf(indexing.projectId)}`}. Keep this browser tab open
          until all of them are done. You can look at other pages of the dashboard meanwhile.
        </p>
      )}
      {indexing?.problem && indexing.projectId === activeProjectId && <ErrorNote>{indexing.problem}</ErrorNote>}
      {actionError && <ErrorNote>{actionError}</ErrorNote>}
      {loadError && loadError !== actionError && <ErrorNote>{loadError}</ErrorNote>}

      {!trees ? (
        loadError ? (
          <button
            type="button"
            onClick={reload}
            className="btn-second px-3 py-1.5 text-xs cursor-pointer"
          >
            Try again
          </button>
        ) : (
          <div
            role="status"
            className="bg-panel border border-line rounded-xl py-16 flex items-center justify-center gap-2 text-xs text-muted"
          >
            <Loader2 className="w-4 h-4 animate-spin motion-reduce:animate-none" />
            Loading the code of this project…
          </div>
        )
      ) : !tree ? (
        <div className="bg-panel border border-line rounded-xl px-6 py-14 flex flex-col items-center gap-3 text-center">
          <h2 className="text-sm font-medium text-ink">
            No code{activeProjectId && ` for ${nameOf(activeProjectId)}`} yet
          </h2>
          <p className="text-xs text-muted leading-relaxed max-w-md">
            Index a folder on this computer now, or connect kode or the Git hook, which send your changes as you
            work. kode sends the code when it first runs semantic_search. Secret files such as .env and keys are
            left out.
          </p>
          <div className="flex flex-wrap justify-center gap-2 pt-1">
            <button
              type="button"
              onClick={pickFolder}
              disabled={busy}
              className="btn-accent px-3 py-1.5 text-xs cursor-pointer disabled:opacity-50"
            >
              Index local folder
            </button>
            <button type="button" onClick={onOpenConnect} className="btn-second px-3 py-1.5 text-xs cursor-pointer">
              Connect kode or the Git hook
            </button>
          </div>
        </div>
      ) : (
        <>
          {trees.length > 1 && (
            <section aria-label="Checkouts" className="bg-panel border border-line rounded-xl p-3 space-y-2">
              <div className="flex items-center justify-between gap-2 px-1">
                <p className="text-xs text-muted">
                  {trees.length} checkouts. Each clone or worktree has an index of its own.
                </p>
                {siblings.length > 1 && (
                  <button
                    type="button"
                    onClick={() => setToDelete(siblings)}
                    className="text-xs text-muted hover:text-red-400 transition-colors cursor-pointer shrink-0"
                  >
                    Delete all…
                  </button>
                )}
              </div>
              <ul className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-2 max-h-52 overflow-y-auto">
                {trees.map((t) => (
                  <li key={t.tree_id}>
                    <button
                      type="button"
                      onClick={() => setSelectedId(t.tree_id)}
                      aria-current={t === tree}
                      title={formatDate(t.updated_at)}
                      className={`w-full h-full text-left px-3 py-2 rounded-lg border transition-colors cursor-pointer ${
                        t === tree
                          ? "bg-panel-3 border-line-strong"
                          : "border-line hover:bg-panel-2"
                      }`}
                    >
                      <span className="block text-xs font-medium text-ink">
                        {!activeProjectId && `${nameOf(t.repo_key)}, `}
                        Updated {formatAgo(t.updated_at)}
                      </span>
                      <span className="block text-[0.6875rem] text-muted mt-0.5">
                        {countFiles(t.file_count)}
                        {t.pending_files > 0 && (
                          <>
                            , <span className="text-amber-400">{t.pending_files} not yet found by meaning</span>
                          </>
                        )}
                      </span>
                    </button>
                  </li>
                ))}
              </ul>
            </section>
          )}

          <div className="bg-panel border border-line rounded-xl overflow-hidden">
            <div className="px-4 sm:px-5 py-4 border-b border-line space-y-3">
              <div className="flex flex-col sm:flex-row sm:items-start justify-between gap-3">
                <div className="min-w-0">
                  <h2 className="text-sm font-semibold text-ink" title={formatDate(tree.updated_at)}>
                    Updated {formatAgo(tree.updated_at)}
                  </h2>
                  <p className="text-xs text-muted leading-relaxed mt-0.5">
                    {countFiles(tree.file_count)} (counted).{" "}
                    {!tree.embedding_model ? (
                      "Search finds them by their words only: this server has no embedding model."
                    ) : tree.pending_files === 0 ? (
                      "Search finds them by their words and by their meaning."
                    ) : (
                      <>
                        <span className="text-amber-400">
                          {tree.pending_files} of them are found by their words, but not yet by their meaning.
                        </span>{" "}
                        The next sync completes this. A folder indexed from this page has to be indexed again.
                      </>
                    )}
                  </p>
                </div>
                <div className="flex bg-panel-2 border border-line rounded-lg p-0.5 shrink-0 w-fit">
                  {(
                    [
                      ["search", "Search code"],
                      ["graph", "Code graph"],
                      ["files", "Files"],
                    ] as const
                  ).map(([key, label]) => (
                    <button
                      key={key}
                      type="button"
                      aria-pressed={tab === key}
                      onClick={() => setTab(key)}
                      className={`px-3 py-1 rounded-md text-xs font-medium transition-colors cursor-pointer ${
                        tab === key ? "bg-ink text-canvas" : "text-muted hover:text-ink"
                      }`}
                    >
                      {label}
                    </button>
                  ))}
                </div>
              </div>

              <div className="flex flex-col-reverse sm:flex-row sm:items-start justify-between gap-3 text-xs text-muted">
                <details className="min-w-0">
                  <summary className="w-fit cursor-pointer hover:text-ink transition-colors">Details</summary>
                  <dl className="mt-2 grid grid-cols-1 sm:grid-cols-[auto_minmax(0,1fr)] gap-x-6 sm:items-center">
                    {(
                      [
                        ["Repository (repo_key)", tree.repo_key, true],
                        ["Checkout (tree_id)", tree.tree_id, true],
                        ["Content hash", tree.root_hash, true],
                        [
                          "Embedding model",
                          tree.embedding_model
                            ? `${tree.embedding_model}, ${tree.embedding_dim} dimensions`
                            : "none",
                        ],
                        ["Searchable parts", tree.chunk_total.toLocaleString("en")],
                        ["Last change received", formatDate(tree.updated_at)],
                      ] as [label: string, value: string, copy?: boolean][]
                    ).map(([label, value, copy]) => (
                      <div key={label} className="contents">
                        <dt>{label}</dt>
                        <dd className="flex items-center gap-1 min-h-7 text-ink-2">
                          <span className={`min-w-0 wrap-anywhere ${copy ? "font-mono" : ""}`}>{value}</span>
                          {copy && <CopyButton text={value} label={`Copy: ${label}`} showNotice={showNotice} />}
                        </dd>
                      </div>
                    ))}
                  </dl>
                  <p className="mt-2 leading-relaxed max-w-2xl">
                    Agents name a checkout by repo_key and tree_id. Checkouts with the same content hash hold the
                    same files. A sync without changes does not move the date. A folder indexed from this page is
                    a copy: index it again after you change it. Secret files such as .env and keys are never
                    indexed.
                  </p>
                </details>
                <div className="flex flex-wrap sm:justify-end gap-x-4 gap-y-2 shrink-0">
                  <button type="button" onClick={pickFolder} disabled={busy} className={quiet}>
                    <FolderUp className="w-3.5 h-3.5" />
                    Index local folder
                  </button>
                  <button type="button" onClick={() => setToDelete([tree])} className={quiet}>
                    <Trash2 className="w-3.5 h-3.5" />
                    Delete…
                  </button>
                </div>
              </div>
            </div>

            {/* Activity keeps what was typed and found while another tab is open. */}
            <Activity mode={tab === "search" ? "visible" : "hidden"}>
              <CodeSearch key={tree.tree_id} token={token} tree={tree} showNotice={showNotice} />
            </Activity>
            <Activity mode={tab === "files" ? "visible" : "hidden"}>
              <FileList key={tree.tree_id} token={token} tree={tree} />
            </Activity>
            {tab === "graph" && (
              <CodeGraphPanel
                key={`${tree.tree_id} ${tree.updated_at}`}
                token={token}
                repoKey={tree.repo_key}
                treeId={tree.tree_id}
              />
            )}
          </div>
        </>
      )}

      <ConfirmDialog
        open={toDelete.length > 0}
        onClose={() => setToDelete([])}
        onConfirm={() => void handleDelete()}
        title={toDelete.length > 1 ? `Delete all ${toDelete.length} checkouts?` : "Delete this checkout?"}
        message={
          `You and your agents can no longer search ${toDelete.length > 1 ? "them" : "it"}: ` +
          `${countFiles(toDelete.reduce((n, t) => n + t.file_count, 0))}` +
          (toDelete.length === 1
            ? `, updated ${formatDate(toDelete[0].updated_at)}, ID ${toDelete[0].tree_id.slice(0, 8)}`
            : "") +
          ". Your files on disk, the facts and the documents stay. The code comes back with the next sync, or when you index the folder again."
        }
        confirmLabel={toDelete.length > 1 ? "Delete all" : "Delete checkout"}
        loading={deleting}
      />
    </div>
  );
}
